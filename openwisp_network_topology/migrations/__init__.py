# Manually written, used during migrations
import json

import swapper
from django.contrib.auth.management import create_permissions


def get_model(apps, app_name, model):
    model_name = swapper.get_model_name(app_name, model)
    model_label = swapper.split(model_name)[0]
    return apps.get_model(model_label, model)


# TODO: Remove once upgrades from pre-1.4 releases are no longer supported.
# Retained only for backward-compatible pre-squash migrations.
def migrate_addresses(apps, schema_editor):
    Node = get_model(apps, "topology", "Node")
    for node in Node.objects.iterator():
        addresses = node.addresses_old.replace(" ", "")
        if addresses.startswith(";"):
            addresses = addresses[1:]
        addresses = addresses[0:-1].split(";")
        node.addresses = json.dumps(addresses)
        node.save()


# TODO: Remove once upgrades from pre-1.4 releases are no longer supported.
# Retained only for backward-compatible pre-squash migrations.
def migrate_openvpn_ids_0012(apps, schema_editor):
    Node = get_model(apps, "topology", "Node")
    queryset = Node.objects.filter(topology__parser="netdiff.OpenvpnParser")
    for node in queryset.iterator():
        # The historical addresses field is now TextField, so the value is
        # the raw JSON string written by jsonfield in older releases (or by
        # migrate_addresses above). Decode it before mutating.
        addresses = node.addresses
        if isinstance(addresses, str):
            addresses = json.loads(addresses)
        if not addresses:
            addresses = [node.label]
        else:
            addresses[0] = node.label
        node.addresses = json.dumps(addresses)
        node.full_clean()
        node.save()


# TODO: Remove once upgrades from pre-1.4 releases are no longer supported.
# Retained only for backward-compatible pre-squash migrations.
def fix_link_properties(apps, schema_editor):
    Link = get_model(apps, "topology", "Link")
    for link in Link.objects.all():
        link.full_clean()
        link.save()


def create_default_permissions(apps, schema_editor):
    for app_config in apps.get_app_configs():
        app_config.models_module = True
        create_permissions(app_config, apps=apps, verbosity=0)
        app_config.models_module = None


def assign_permissions_to_groups(apps, schema_editor):
    create_default_permissions(apps, schema_editor)

    Group = apps.get_model("openwisp_users", "Group")
    try:
        admin = Group.objects.get(name="Administrator")
        operator = Group.objects.get(name="Operator")
    # consider failures custom cases
    # that do not have to be dealt with
    except Group.DoesNotExist:
        return

    Permission = apps.get_model("auth", "Permission")
    manage_operations = ("add", "change", "delete", "view")
    operator_codenames = {
        f"{operation}_{model}"
        for model in ("link", "node")
        for operation in manage_operations
    } | {"view_topology"}
    admin_codenames = operator_codenames | {
        f"{operation}_topology" for operation in ("add", "change", "delete")
    }

    admin_perms = list(
        Permission.objects.filter(
            content_type__app_label="topology",
            codename__in=admin_codenames,
        )
    )
    operator_perms = [
        perm for perm in admin_perms if perm.codename in operator_codenames
    ]
    operator.permissions.add(*operator_perms)
    admin.permissions.add(*admin_perms)
