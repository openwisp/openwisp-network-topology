from django.apps import apps
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase

from ..migrations import assign_permissions_to_groups

REPLACED_MIGRATIONS = [
    ("topology", "0001_initial"),
    ("topology", "0002_snapshot"),
    ("topology", "0003_link_status_and_openvpn_parser"),
    ("topology", "0004_fixed_target_link_set"),
    ("topology", "0005_default_operator_permission"),
    ("topology", "0006_reformat_addresses"),
    ("topology", "0007_create_new_address_field"),
    ("topology", "0008_migrate_addresses_data"),
    ("topology", "0009_remove_old_addresses"),
    ("topology", "0010_properties_json"),
    ("topology", "0011_fix_link_properties"),
    ("topology", "0012_update_openvpn_netjson_ids"),
    ("topology", "0013_add_user_defined_properties_field"),
    ("topology", "0014_remove_snapshot_organization"),
    ("topology", "0015_shareable_topology_node_link"),
    ("topology", "0016_alter_topology_parser"),
    ("topology", "0017_migrate_to_django_jsonfield"),
]


class TestMigrationGraph(TestCase):
    def test_squashed_migration_replaces_expected_history(self):
        loader = MigrationLoader(connection)
        squashed_key = ("topology", "0001_squashed_0017")
        self.assertIn(squashed_key, loader.disk_migrations)
        self.assertIn(squashed_key, loader.graph.nodes)
        squashed = loader.disk_migrations[squashed_key]
        self.assertEqual(squashed.replaces, REPLACED_MIGRATIONS)
        self.assertTrue(squashed.initial)
        for migration_key in REPLACED_MIGRATIONS:
            self.assertIn(migration_key, loader.disk_migrations)

    def test_device_integration_migrations_resolve(self):
        loader = MigrationLoader(connection)
        expected_device_migrations = [
            ("topology_device", "0001_initial"),
            ("topology_device", "0002_wifimesh"),
            ("topology_device", "0003_wifimesh_permissions"),
        ]
        for migration_key in expected_device_migrations:
            self.assertIn(migration_key, loader.graph.nodes)

    def test_assign_permissions_to_groups(self):
        Group = apps.get_model("openwisp_users", "Group")
        admin = Group.objects.get(name="Administrator")
        operator = Group.objects.get(name="Operator")
        other_ct = ContentType.objects.create(app_label="other_app", model="node")
        other_perm = Permission.objects.create(
            content_type=other_ct,
            codename="view_node",
            name="Can view other node",
        )
        topology_models_module = apps.get_app_config("topology").models_module
        self.assertIsNotNone(topology_models_module)
        historical_apps = MigrationLoader(connection).project_state().apps
        operator_expected = {
            ("topology", f"{op}_{model}")
            for model in ("link", "node")
            for op in ("add", "change", "delete", "view")
        } | {("topology", "view_topology")}
        admin_expected = operator_expected | {
            ("topology", "add_topology"),
            ("topology", "change_topology"),
            ("topology", "delete_topology"),
        }
        for delete_permissions in (False, True):
            with self.subTest(delete_permissions=delete_permissions):
                sid = transaction.savepoint()
                try:
                    admin.permissions.clear()
                    operator.permissions.clear()
                    if delete_permissions:
                        Permission.objects.filter(
                            content_type__app_label="topology"
                        ).delete()
                        self.assertEqual(
                            Permission.objects.filter(
                                content_type__app_label="topology"
                            ).count(),
                            0,
                        )
                    assign_permissions_to_groups(historical_apps, None)
                    self.assertEqual(
                        apps.get_app_config("topology").models_module,
                        topology_models_module,
                    )
                    admin_actual = set(
                        admin.permissions.values_list(
                            "content_type__app_label", "codename"
                        )
                    )
                    operator_actual = set(
                        operator.permissions.values_list(
                            "content_type__app_label", "codename"
                        )
                    )
                    self.assertEqual(admin_actual, admin_expected)
                    self.assertEqual(operator_actual, operator_expected)
                    self.assertEqual(admin.permissions.count(), len(admin_expected))
                    self.assertEqual(
                        operator.permissions.count(), len(operator_expected)
                    )
                    self.assertNotIn(other_perm, admin.permissions.all())
                    self.assertNotIn(other_perm, operator.permissions.all())
                finally:
                    transaction.savepoint_rollback(sid)

    def test_assign_permissions_to_groups_missing_group(self):
        Group = apps.get_model("openwisp_users", "Group")
        historical_apps = MigrationLoader(connection).project_state().apps
        for missing_name, remaining_name in (
            ("Operator", "Administrator"),
            ("Administrator", "Operator"),
        ):
            with self.subTest(missing_group=missing_name):
                sid = transaction.savepoint()
                try:
                    remaining = Group.objects.get(name=remaining_name)
                    remaining.permissions.clear()
                    Group.objects.filter(name=missing_name).delete()

                    assign_permissions_to_groups(historical_apps, None)

                    self.assertEqual(remaining.permissions.count(), 0)
                finally:
                    transaction.savepoint_rollback(sid)
