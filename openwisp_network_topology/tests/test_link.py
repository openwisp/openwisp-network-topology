from unittest import mock

import swapper
from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import TestCase

from openwisp_users.tests.utils import TestOrganizationMixin
from openwisp_utils.tests import capture_stdout, catch_signal

from ..tasks import handle_disabled_organization
from ..utils import is_write_blocked, link_status_changed
from .utils import CreateGraphObjectsMixin

Link = swapper.load_model("topology", "Link")
Node = swapper.load_model("topology", "Node")
Topology = swapper.load_model("topology", "Topology")


class TestLink(TestOrganizationMixin, CreateGraphObjectsMixin, TestCase):
    topology_model = Topology
    node_model = Node
    link_model = Link

    def setUp(self):
        org = self._create_org()
        t = self._create_topology(organization=org)
        self._create_node(
            label="node1", addresses=["192.168.0.1"], topology=t, organization=org
        )
        self._create_node(
            label="node2", addresses=["192.168.0.2"], topology=t, organization=org
        )

    def _get_nodes(self):
        return self.node_model.objects.all()

    def test_str(self):
        t = self.topology_model.objects.first()
        node1, node2 = self._get_nodes()
        link = t._create_link(source=node1, target=node2, cost=1.0)
        self.assertIsInstance(str(link), str)

    def test_clean_properties(self):
        t = self.topology_model.objects.first()
        node1, node2 = self._get_nodes()
        link = t._create_link(source=node1, target=node2, cost=1.0, properties=None)
        link.full_clean()
        self.assertEqual(link.properties, {})

    def test_clean_properties_status(self):
        t = self.topology_model.objects.first()
        node1, node2 = self._get_nodes()
        link = t._create_link(
            source=node1, target=node2, cost=1.0, properties={"status": "up"}
        )
        link.full_clean()
        # status must not be saved in properties or it will override the real status
        self.assertEqual(link.properties, {})

    def test_same_source_and_target_id(self):
        t = self.topology_model.objects.first()
        node_id = self.node_model.objects.first().pk
        link = t._create_link(source_id=node_id, target_id=node_id, cost=1)
        with self.assertRaises(ValidationError):
            link.full_clean()

    def test_same_source_and_target(self):
        t = self.topology_model.objects.first()
        node = self.node_model.objects.first()
        link = t._create_link(source=node, target=node, cost=1)
        with self.assertRaises(ValidationError):
            link.full_clean()

    def test_json(self):
        t = self.topology_model.objects.first()
        node1, node2 = self._get_nodes()
        link = t._create_link(
            source=node1,
            target=node2,
            cost=1.0,
            cost_text="100mbit/s",
            properties={"pretty": True},
        )
        self.assertEqual(
            dict(link.json(dict=True)),
            {
                "source": "192.168.0.1",
                "target": "192.168.0.2",
                "cost": 1.0,
                "cost_text": "100mbit/s",
                "properties": {
                    "pretty": True,
                    "status": "up",
                    "created": link.created,
                    "modified": link.modified,
                    "status_changed": link.status_changed,
                },
            },
        )
        self.assertIsInstance(link.json(), str)
        link.status = "down"
        link.save()
        link.refresh_from_db()
        netjson = link.json(dict=True)
        with self.subTest("status should not be saved in properties"):
            self.assertNotIn("status", link.properties)
        with self.subTest("status should not be overridden"):
            self.assertEqual(netjson["properties"]["status"], "down")
        with self.subTest("testing original=True"):
            netjson = link.json(dict=True, original=True)
            self.assertNotIn("status", netjson["properties"])
            self.assertNotIn("status_changed", netjson["properties"])
            self.assertNotIn("created", netjson["properties"])
            self.assertNotIn("modified", netjson["properties"])

    def test_get_from_nodes(self):
        t = self.topology_model.objects.first()
        node1, node2 = self._get_nodes()
        link = t._create_link(
            source=node1,
            target=node2,
            cost=1.0,
            cost_text="100mbit/s",
            properties={"pretty": True},
        )
        link.full_clean()
        link.save()
        with self.assertNumQueries(1):
            link = self.link_model.get_from_nodes("192.168.0.1", "192.168.0.2", t)
            self.assertEqual(is_write_blocked(link.topology), False)
            self.assertEqual(is_write_blocked(link.source), False)
            self.assertEqual(is_write_blocked(link.target), False)
        self.assertIsInstance(link, self.link_model)
        link = self.link_model.get_from_nodes("wrong", "wrong", t)
        self.assertIsNone(link)

    def test_status_change_signal_sent(self):
        self.signal_was_called = False
        t = self.topology_model.objects.first()
        node1, node2 = self._get_nodes()
        with catch_signal(link_status_changed) as handler:
            link = t._create_link(source=node1, target=node2, cost=1.0, status="up")
            link.save()
            handler.assert_not_called()
        with catch_signal(link_status_changed) as handler:
            link.status = "down"
            link.save()
        handler.assert_called_once_with(
            link=link, sender=self.link_model, signal=link_status_changed
        )
        self.assertEqual(link.status, "down")

    def test_validate_organization(self):
        org1 = self._get_org()
        org1_topology = self.topology_model.objects.first()
        org1_node1, org1_node2 = self._get_nodes()
        shared_topology = self._create_topology(label="shared", organization=None)
        org2 = self._create_org(name="org2")
        org2_node1 = self._create_node(
            label="org2_node1",
            addresses=["192.168.0.3"],
            topology=shared_topology,
            organization=org2,
        )

        with self.subTest("Test toplogy and nodes belongs to different organizations"):
            # Test source node
            link = self.link_model(
                source=org2_node1,
                target=org2_node1,
                cost=1.0,
                cost_text="100mbit/s",
                topology=org1_topology,
            )
            with self.assertRaises(ValidationError) as context_manager:
                link.full_clean()
            source_expected_error = (
                "Source node and topology should have same organization."
            )
            target_expected_error = (
                "Target node and topology should have same organization."
            )
            self.assertIn(
                source_expected_error, context_manager.exception.message_dict["source"]
            )
            self.assertIn(
                target_expected_error, context_manager.exception.message_dict["target"]
            )

        with self.subTest("Test link gets organization of non-shared topology"):
            link = self.link_model(
                source=org1_node1,
                target=org1_node2,
                cost=1.0,
                cost_text="100mbit/s",
                topology=org1_topology,
            )
            link.full_clean()
            self.assertEqual(link.organization, org1_topology.organization)

        with self.subTest("Test non-shared link of shared topology"):
            # Since source and target nodes belong to the same organization,
            # link will get organization of the nodes
            source_node = self._create_node(
                label="org1_node1_shared_topology",
                addresses=["10.0.0.1"],
                topology=shared_topology,
                organization=org1,
            )
            target_node = self._create_node(
                label="org1_node2_shared_topology",
                addresses=["10.0.0.2"],
                topology=shared_topology,
                organization=org1,
            )
            link = self.link_model(
                source=source_node,
                target=target_node,
                cost=1.0,
                cost_text="100mbit/s",
                topology=shared_topology,
            )
            link.full_clean()
            self.assertEqual(link.organization, org1)

        with self.subTest("Test shared link of shared topology"):
            # Since source and target nodes belongs to different organizations,
            # link will be shared.
            source_node = self._create_node(
                label="org1_node1_shared_topology",
                addresses=["10.0.0.3"],
                topology=shared_topology,
                organization=org1,
            )
            target_node = self._create_node(
                label="org2_node1_shared_topology",
                addresses=["10.0.0.4"],
                topology=shared_topology,
                organization=org2,
            )
            link = self.link_model(
                source=source_node,
                target=target_node,
                cost=1.0,
                cost_text="100mbit/s",
                topology=shared_topology,
            )
            link.full_clean()
            self.assertEqual(link.organization, None)

    def test_user_properties_in_json(self):
        t = self.topology_model.objects.first()
        node1, node2 = self._get_nodes()
        link = self.link_model(
            source=node1, target=node2, cost=1.0, cost_text="100mbit/s", topology=t
        )
        link.properties = {"wired": True}
        link.user_properties = {"user_property": True}
        link.full_clean()
        link.save()

        with self.subTest("view json when original is False"):
            data = link.json(dict=True)
            self.assertIn("wired", data["properties"])
            self.assertIn("user_property", data["properties"])

        with self.subTest("view json when original is True"):
            data = link.json(dict=True, original=True)
            self.assertIn("wired", data["properties"])
            self.assertNotIn("user_property", data["properties"])

    def test_clean_disabled_organization(self):
        topology = self.topology_model.objects.first()
        node1, node2 = self._get_nodes()
        link = topology._create_link(source=node1, target=node2, cost=1.0)
        topology.organization.is_active = False
        topology.organization.save(update_fields=["is_active"])
        with self.assertRaises(ValidationError):
            link.full_clean()

    def test_mark_organization_links_down(self):
        topology = self.topology_model.objects.first()
        node1, node2 = self._get_nodes()
        link = topology._create_link(source=node1, target=node2, cost=1.0, status="up")
        link.full_clean()
        link.save()
        topology.organization.is_active = False
        topology.organization.save(update_fields=["is_active"])
        with catch_signal(link_status_changed) as handler:
            self.link_model.mark_organization_links_down(topology.organization_id)
        handler.assert_called_once_with(
            link=link, sender=self.link_model, signal=link_status_changed
        )
        link.refresh_from_db()
        self.assertEqual(link.status, "down")

    def test_organization_disabled_signal_marks_links_down(self):
        topology = self.topology_model.objects.first()
        node1, node2 = self._get_nodes()
        link = topology._create_link(source=node1, target=node2, cost=1.0, status="up")
        link.full_clean()
        link.save()
        with catch_signal(link_status_changed) as handler:
            with self.captureOnCommitCallbacks(execute=True):
                topology.organization.is_active = False
                topology.organization.save(update_fields=["is_active"])
        handler.assert_called_once_with(
            link=link, sender=self.link_model, signal=link_status_changed
        )
        link.refresh_from_db()
        self.assertEqual(link.status, "down")

    def test_disabled_organization_cleanup_includes_shared_link_endpoints(self):
        organization = self._create_org(name="shared-disabled")
        active_org = self._create_org(name="shared-active")
        topology = self._create_topology(label="shared", organization=None)
        source = self._create_node(topology=topology, organization=organization)
        target = self._create_node(
            topology=topology, organization=active_org, addresses=["10.0.0.2"]
        )
        source_link = self._create_link(topology=topology, source=source, target=target)
        other = self._create_node(
            topology=topology, organization=active_org, addresses=["10.0.0.3"]
        )
        target_link = self._create_link(topology=topology, source=other, target=source)
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        handle_disabled_organization(organization.pk)
        source_link.refresh_from_db()
        target_link.refresh_from_db()
        self.assertEqual(source_link.status, "down")
        self.assertEqual(target_link.status, "down")

    def test_delayed_organization_cleanup_skips_reenabled_organization(self):
        topology = self.topology_model.objects.first()
        source, target = self._get_nodes()
        link = self._create_link(topology=topology, source=source, target=target)
        organization = topology.organization
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        organization.is_active = True
        organization.save(update_fields=["is_active"])
        handle_disabled_organization(organization.pk)
        link.refresh_from_db()
        self.assertEqual(link.status, "up")

    @mock.patch("openwisp_network_topology.tasks.handle_disabled_organization.delay")
    def test_organization_cleanup_not_queued_after_rollback(self, mocked_delay):
        organization = self.topology_model.objects.first().organization
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaisesMessage(ValueError, "rollback"):
                with transaction.atomic():
                    organization.is_active = False
                    organization.save(update_fields=["is_active"])
                    raise ValueError("rollback")
        mocked_delay.assert_not_called()

    def test_direct_save_disabled_organization(self):
        topology = self.topology_model.objects.first()
        source, target = self._get_nodes()
        link = topology._create_link(source=source, target=target, cost=1)
        link.save()
        topology.organization.is_active = False
        topology.organization.save(update_fields=["is_active"])

        with self.subTest("create"):
            new_link = topology._create_link(source=source, target=target, cost=2)
            with self.assertRaises(ValidationError):
                new_link.save()
            self.assertEqual(self.link_model.objects.filter(pk=new_link.pk).count(), 0)

        with self.subTest("update"):
            link.cost = 3
            with self.assertRaises(ValidationError):
                link.save()
            link.refresh_from_db()
            self.assertEqual(link.cost, 1)

    @capture_stdout()
    def test_cleanup_continues_after_broadcast_failure(self, output):
        topology = self.topology_model.objects.first()
        source, target = self._get_nodes()
        first_link = self._create_link(topology=topology, source=source, target=target)
        second_link = self._create_link(topology=topology, source=target, target=source)
        with mock.patch(
            "openwisp_network_topology.base.link.update_topology.send",
            side_effect=RuntimeError("channel layer unavailable"),
        ) as mocked_broadcast, catch_signal(link_status_changed) as handler:
            self.link_model.mark_down(
                self.link_model.objects.filter(pk__in=[first_link.pk, second_link.pk])
            )
        first_link.refresh_from_db()
        second_link.refresh_from_db()
        self.assertEqual(first_link.status, "down")
        self.assertEqual(second_link.status, "down")
        self.assertEqual(handler.call_count, 2)
        self.assertEqual(mocked_broadcast.call_count, 2)
        self.assertEqual(output.getvalue().count("RuntimeError"), 2)

    def test_cannot_reassign_disabled_organization(self):
        disabled_org = self._create_org(name="disabled")
        active_org = self._create_org(name="active")
        topology = self._create_topology(organization=None)
        source = self._create_node(topology=topology, organization=disabled_org)
        target = self._create_node(
            topology=topology, organization=disabled_org, addresses=["192.168.0.2"]
        )
        link = self._create_link(topology=topology, source=source, target=target)
        active_source = self._create_node(
            topology=topology, organization=active_org, addresses=["192.168.0.3"]
        )
        active_target = self._create_node(
            topology=topology, organization=active_org, addresses=["192.168.0.4"]
        )
        disabled_org.is_active = False
        disabled_org.save(update_fields=["is_active"])
        link.source = active_source
        link.target = active_target
        link.organization = active_org

        with self.subTest("validation"):
            with self.assertRaises(ValidationError):
                link.full_clean()

        with self.subTest("direct save"):
            with self.assertRaises(ValidationError):
                link.save()
            link.refresh_from_db()
            self.assertEqual(link.organization_id, disabled_org.pk)
            self.assertEqual(link.source_id, source.pk)
            self.assertEqual(link.target_id, target.pk)

    def test_create_rejects_cached_active_organization(self):
        topology = self.topology_model.objects.first()
        source, target = self._get_nodes()
        link = topology._create_link(source=source, target=target, cost=1)
        organization = topology.organization
        type(organization).objects.filter(pk=organization.pk).update(is_active=False)
        with self.assertRaises(ValidationError):
            link.save()
        self.assertEqual(self.link_model.objects.filter(pk=link.pk).count(), 0)

    def test_cleanup_includes_links_after_topology_reassignment(self):
        topology = self.topology_model.objects.first()
        source, target = self._get_nodes()
        link = self._create_link(topology=topology, source=source, target=target)
        new_org = self._create_org(name="new-owner")
        topology.organization = new_org
        topology.full_clean()
        topology.save()
        new_org.is_active = False
        new_org.save(update_fields=["is_active"])
        handle_disabled_organization(new_org.pk)
        link.refresh_from_db()
        self.assertEqual(link.status, "down")

    def test_cleanup_skips_organization_enabled_before_link_write(self):
        topology = self.topology_model.objects.first()
        source, target = self._get_nodes()
        link = self._create_link(topology=topology, source=source, target=target)
        organization = topology.organization
        organization.is_active = False
        organization.save(update_fields=["is_active"])

        def enable_before_write():
            organization.is_active = True
            organization.save(update_fields=["is_active"])
            return link.modified

        with mock.patch(
            "openwisp_network_topology.base.link.now", side_effect=enable_before_write
        ), catch_signal(link_status_changed) as handler:
            handle_disabled_organization(organization.pk)
        link.refresh_from_db()
        self.assertEqual(link.status, "up")
        handler.assert_not_called()

    def test_create_rejects_topology_reassigned_to_disabled_organization(self):
        topology = self.topology_model.objects.select_related("organization").first()
        source, target = self._get_nodes()
        disabled_org = self._create_org(name="disabled-topology-owner")
        self.topology_model.objects.filter(pk=topology.pk).update(
            organization_id=disabled_org.pk
        )
        disabled_org.is_active = False
        disabled_org.save(update_fields=["is_active"])
        link = self.link_model(
            topology=topology,
            source=source,
            target=target,
            cost=1,
        )

        with self.assertRaises(ValidationError):
            link.save()
        self.assertEqual(self.link_model.objects.filter(pk=link.pk).exists(), False)
