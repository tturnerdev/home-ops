"""Set NetBox up for the MCP server in kubernetes/apps/mcp/netbox.

Run by the netbox-mcp-setup Job (../mcp-setup-job.yaml) with NetBox's own
image, environment and database. Every run makes NetBox match this file, so
re-runs are harmless:

- the user claude-mcp: active, API only (no password), a superuser. The MCP
  server may read, change and delete all data, and only a superuser's rights
  also cover the rows of custom object types created later: each type is an
  object type of its own, which object permissions would have to list.
- its one API token, the v2 token in NETBOX_MCP_TOKEN (nbt_<key>.<secret>):
  write-enabled, without expiry, usable from NETBOX_MCP_ALLOWED_IPS only. Any
  other token of the user is deleted.
- no "mcp: ..." object permissions, which it had before it was a superuser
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
from netaddr import IPNetwork  # noqa: E402

from extras.models import Script, ScriptModule  # noqa: E402
from users.constants import TOKEN_PREFIX  # noqa: E402
from users.models import ObjectPermission, Token, User  # noqa: E402

USERNAME = "claude-mcp"
TOKEN_DESCRIPTION = "MCP server (kubernetes/apps/mcp/netbox)"
MODULE_FILE = "netbox_mcp_server_extended.py"
SCRIPT_CLASS = "MCPWriteValidator"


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
    user.is_superuser = True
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


def remove_permissions() -> None:
    """Delete the "mcp: ..." object permissions of earlier versions of this script."""
    removed, _ = ObjectPermission.objects.filter(name__startswith="mcp: ").delete()
    if removed:
        print("earlier 'mcp: ...' object permissions: removed")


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
        remove_permissions()
        ensure_script_module()
    print("done")


if __name__ == "__main__":
    main()
