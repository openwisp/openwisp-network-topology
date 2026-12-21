from datetime import timedelta
from unittest import mock

import responses
import swapper
from django.core.exceptions import ValidationError
from django.test import TestCase
from freezegun import freeze_time
from netdiff import OlsrParser

from openwisp_utils.tests import capture_any_output, capture_stdout

from ..tasks import handle_update_topology
from .utils import CreateGraphObjectsMixin, CreateOrgMixin, LoadMixin

Link = swapper.load_model("topology", "Link")
Node = swapper.load_model("topology", "Node")
Topology = swapper.load_model("topology", "Topology")


class TestTopology(CreateOrgMixin, CreateGraphObjectsMixin, LoadMixin, TestCase):
    topology_model = Topology
    node_model = Node
    link_model = Link
    maxDiff = None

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

    def _set_receive(self, expiration_time=0, parser="netdiff.NetJsonParser"):
        t = self.topology_model.objects.first()
        t.parser = parser
        t.strategy = "receive"
        t.key = "test"
        t.expiration_time = expiration_time
        t.save()
        return t

    def test_str(self):
        t = self.topology_model.objects.first()
        self.assertIsInstance(str(t), str)

    def test_parser(self):
        t = self.topology_model.objects.first()
        self.assertIs(t.parser_class, OlsrParser)

    def test_json_empty(self):
        t = self.topology_model.objects.first()
        self.node_model.objects.all().delete()
        graph = t.json(dict=True)
        self.assertDictEqual(
            graph,
            {
                "type": "NetworkGraph",
                "protocol": "OLSR",
                "version": "0.8",
                "metric": "ETX",
                "label": t.label,
                "id": str(t.id),
                "parser": t.parser,
                "created": t.created,
                "modified": t.modified,
                "nodes": [],
                "links": [],
            },
        )

    def test_json(self):
        node1, node2 = self._get_nodes()
        t = self.topology_model.objects.first()
        node3 = t._create_node(addresses=["192.168.0.3"], label="node3")
        node3.save()
        link = t._create_link(source=node1, target=node2, cost=1)
        link.save()
        l2 = t._create_link(source=node1, target=node3, cost=1)
        l2.save()
        graph = t.json(dict=True)
        self.assertDictEqual(
            dict(graph),
            {
                "type": "NetworkGraph",
                "protocol": "OLSR",
                "version": "0.8",
                "metric": "ETX",
                "label": t.label,
                "id": str(t.id),
                "parser": t.parser,
                "created": t.created,
                "modified": t.modified,
                "nodes": [
                    dict(node1.json(dict=True)),
                    dict(node2.json(dict=True)),
                    dict(node3.json(dict=True)),
                ],
                "links": [dict(link.json(dict=True)), dict(l2.json(dict=True))],
            },
        )
        self.assertIsInstance(t.json(), str)

    @responses.activate
    def test_empty_diff(self):
        t = self.topology_model.objects.first()
        t.parser = "netdiff.NetJsonParser"
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9090",
            body=t.json(original=True),
            content_type="application/json",
        )
        self.assertDictEqual(
            t.diff(), {"added": None, "removed": None, "changed": None}
        )

    @responses.activate
    def test_update_all_attributes(self):
        t = self.topology_model.objects.first()
        t.parser = "netdiff.NetJsonParser"
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9090",
            body=self._load("static/netjson-1-link.json"),
            content_type="application/json",
        )
        t.protocol = None
        t.version = None
        t.metric = None
        t.update()
        t.refresh_from_db()
        self.assertEqual(t.protocol, "OLSR")
        self.assertEqual(t.version, "0.8")
        self.assertEqual(t.metric, "ETX")

    @responses.activate
    def test_update_added(self):
        t = self.topology_model.objects.first()
        t.parser = "netdiff.NetJsonParser"
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9090",
            body=self._load("static/netjson-1-link.json"),
            content_type="application/json",
        )
        self.node_model.objects.all().delete()
        t.update()
        self.assertEqual(self.node_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.count(), 1)
        node1 = self.node_model.get_from_address("192.168.0.1", t)
        node2 = self.node_model.get_from_address("192.168.0.2", t)
        self.assertEqual(node1.local_addresses, ["10.0.0.1"])
        self.assertEqual(node1.properties, {"gateway": True})
        link = self.link_model.objects.first()
        self.assertIn(link.source, [node1, node2])
        self.assertIn(link.target, [node1, node2])
        self.assertEqual(link.cost, 1.0)
        self.assertEqual(link.properties, {"pretty": True})
        # ensure repeating the action is idempotent
        t.update()
        self.assertEqual(self.node_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.count(), 1)

    @responses.activate
    def test_update_changed(self):
        t = self.topology_model.objects.first()
        t.parser = "netdiff.NetJsonParser"
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9090",
            body=self._load("static/netjson-1-link.json"),
            content_type="application/json",
        )
        self.node_model.objects.all().delete()
        t.update()
        node = self.node_model.get_from_address("192.168.0.2", topology=t)
        self.assertEqual(node.label, "")
        self.assertEqual(node.addresses, ["192.168.0.2"])
        link = self.link_model.objects.first()
        self.assertEqual(link.properties, {"pretty": True})
        self.assertEqual(link.cost, 1.0)
        self.assertEqual(link.cost_text, "10 Mbps")
        # now change
        t.url = t.url.replace("9090", "9091")
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9091",
            body=self._load("static/netjson-2-links.json"),
            content_type="application/json",
        )
        t.update()
        self.assertEqual(self.node_model.objects.count(), 3)
        # test changed properties for existing node
        node = self.node_model.get_from_address("192.168.0.2", topology=t)
        self.assertEqual(node.label, "node2")
        self.assertEqual(node.addresses, ["192.168.0.2", "10.0.0.2"])
        # test added node with properties
        node = self.node_model.get_from_address("192.168.0.3", topology=t)
        self.assertEqual(node.label, "node3")
        self.assertEqual(node.addresses, ["192.168.0.3", "10.0.0.3"])
        self.assertEqual(self.link_model.objects.count(), 2)
        link.refresh_from_db()
        self.assertEqual(link.properties, {"pretty": True})
        self.assertEqual(link.cost, 1.5)
        self.assertEqual(link.cost_text, "15 Mbps")
        link = self.link_model.get_from_nodes(
            source="192.168.0.1", target="192.168.0.3", topology=t
        )
        self.assertEqual(link.properties, {"pretty": False})
        self.assertEqual(link.cost, 2.0)
        self.assertEqual(link.cost_text, "20 Mbps")

    @responses.activate
    def test_update_removed(self):
        t = self.topology_model.objects.first()
        t.parser = "netdiff.NetJsonParser"
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9090",
            body=self._load("static/netjson-2-links.json"),
            content_type="application/json",
        )
        self.node_model.objects.all().delete()
        t.update()
        self.assertEqual(self.node_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.count(), 2)
        # now change
        t.url = t.url.replace("9090", "9091")
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9091",
            body=self._load("static/netjson-1-link.json"),
            content_type="application/json",
        )
        t.update()
        self.assertEqual(self.node_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.filter(status="down").count(), 1)
        link = self.link_model.objects.filter(status="down").first()
        self.assertIn("192.168.0.3", [link.source.netjson_id, link.target.netjson_id])
        self.assertEqual(link.cost, 2.0)

    @responses.activate
    def test_update_status_existing_link(self):
        t = self.topology_model.objects.first()
        t.parser = "netdiff.NetJsonParser"
        t.save()
        n1 = self.node_model.objects.all()[0]
        n2 = self.node_model.objects.all()[1]
        link = t._create_link(
            source=n1, target=n2, cost=1, status="down", properties={"pretty": True}
        )
        link.full_clean()
        link.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9090",
            body=self._load("static/netjson-1-link.json"),
            content_type="application/json",
        )
        t.update()
        self.assertEqual(self.node_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.count(), 1)
        link.refresh_from_db()
        self.assertEqual(link.status, "up")

    def test_topology_url_empty(self):
        t = self.topology_model(
            label="test", parser="netdiff.NetJsonParser", strategy="fetch"
        )
        with self.assertRaises(ValidationError):
            t.full_clean()

    def test_topology_key_empty(self):
        t = self.topology_model(
            label="test", parser="netdiff.NetJsonParser", strategy="receive", key=""
        )
        with self.assertRaises(ValidationError):
            t.full_clean()

    def _test_receive_added(self, expiration_time=0):
        self.node_model.objects.all().delete()
        t = self._set_receive(expiration_time)
        data = self._load("static/netjson-1-link.json")
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.count(), 1)
        node1 = self.node_model.get_from_address("192.168.0.1", t)
        node2 = self.node_model.get_from_address("192.168.0.2", t)
        self.assertEqual(node1.local_addresses, ["10.0.0.1"])
        self.assertEqual(node1.properties, {"gateway": True})
        link = self.link_model.objects.first()
        self.assertIn(link.source, [node1, node2])
        self.assertIn(link.target, [node1, node2])
        self.assertEqual(link.cost, 1.0)
        self.assertEqual(link.properties, {"pretty": True})
        # ensure repeating the action is idempotent
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.count(), 1)

    def test_receive_added(self):
        self._test_receive_added()

    def _test_receive_changed(self, expiration_time=0):
        t = self._set_receive(expiration_time)
        self.node_model.objects.all().delete()
        data = self._load("static/netjson-1-link.json")
        t.receive(data)
        link = self.link_model.objects.first()
        # now change
        data = self._load("static/netjson-2-links.json")
        t.receive(data)
        link.refresh_from_db()
        self.assertEqual(self.node_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.count(), 2)
        self.assertEqual(link.cost, 1.5)

    def test_receive_changed(self):
        self._test_receive_changed()

    def test_receive_removed(self):
        t = self._set_receive()
        self.node_model.objects.all().delete()
        data = self._load("static/netjson-2-links.json")
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.count(), 2)
        # now change
        data = self._load("static/netjson-1-link.json")
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.filter(status="down").count(), 1)
        link = self.link_model.objects.filter(status="down").first()
        self.assertIn("192.168.0.3", [link.source.netjson_id, link.target.netjson_id])
        self.assertEqual(link.cost, 2.0)

    def test_receive_removed_bug(self):
        t = self._set_receive(parser="netdiff.OpenvpnParser")
        self.node_model.objects.all().delete()
        data = self._load("static/openvpn.txt")
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 4)
        self.assertEqual(self.link_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.filter(status="up").count(), 3)
        self.assertEqual(self.link_model.objects.filter(status="down").count(), 0)
        data = self._load("static/openvpn-0-links.txt")
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 4)
        self.assertEqual(self.link_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.filter(status="down").count(), 3)
        self.assertEqual(self.link_model.objects.filter(status="up").count(), 0)
        t.refresh_from_db()
        netjson = t.json(dict=True)
        for link in self.link_model.objects.all():
            for attr in ["status", "status_changed", "created", "modified"]:
                with self.subTest(f"{attr} should not be saved in properties ({link})"):
                    self.assertNotIn(attr, link.properties)
        for link in netjson["links"]:
            with self.subTest(f"status should be down ({link})"):
                self.assertEqual(link["properties"]["status"], "down")
            for attr in ["status_changed", "created", "modified"]:
                with self.subTest(f"{attr} should be present in properties ({link})"):
                    self.assertIn(attr, link["properties"])
        for node in netjson["nodes"]:
            for attr in ["created", "modified"]:
                with self.subTest(f"{attr} should be present in properties ({node})"):
                    self.assertIn(attr, node["properties"])

    def test_receive_status_existing_link(self):
        t = self._set_receive()
        n1 = self.node_model.objects.all()[0]
        n2 = self.node_model.objects.all()[1]
        link = t._create_link(
            source=n1, target=n2, cost=1, status="down", properties={"pretty": True}
        )
        link.full_clean()
        link.save()
        data = self._load("static/netjson-1-link.json")
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.count(), 1)
        link.refresh_from_db()
        self.assertEqual(link.status, "up")

    def test_multiple_receive_added(self):
        self._test_receive_added(expiration_time=50)

    def test_multiple_receive_changed(self):
        self._test_receive_changed(expiration_time=50)

    def test_multiple_receive_removed(self):
        with freeze_time() as frozen_time:
            t = self._set_receive(expiration_time=1)
            data = self._load("static/netjson-2-links.json")
            for sleep_time in [0, 1.2, 1]:
                frozen_time.tick(timedelta(seconds=sleep_time))
                t.receive(data)
                self.assertEqual(self.node_model.objects.count(), 3)
                self.assertEqual(self.link_model.objects.count(), 2)
                self.assertEqual(
                    self.link_model.objects.filter(status="down").count(), 0
                )
            # receive change
            data = self._load("static/netjson-1-link.json")
            t.receive(data)
            self.assertEqual(self.node_model.objects.count(), 3)
            self.assertEqual(self.link_model.objects.count(), 2)
            # expiration_time has not expired
            self.assertEqual(self.link_model.objects.filter(status="down").count(), 0)
            # expiration_time has now expired for 1 link
            frozen_time.tick(timedelta(seconds=1.2))
            t.receive(data)
            self.assertEqual(self.link_model.objects.filter(status="down").count(), 1)
            link = self.link_model.objects.filter(status="down").first()
            self.assertIn(
                "192.168.0.3", [link.source.netjson_id, link.target.netjson_id]
            )
            self.assertEqual(link.cost, 2.0)

    def test_multiple_receive_split_network(self):
        def _assert_split_topology(self, topology):
            self.assertEqual(self.node_model.objects.count(), 4)
            self.assertEqual(self.link_model.objects.filter(status="up").count(), 2)
            self.assertEqual(self.link_model.objects.filter(status="down").count(), 0)
            link = self.link_model.get_from_nodes(
                "192.168.0.1", "192.168.0.2", topology
            )
            self.assertIsNotNone(link)
            self.assertEqual(link.status, "up")
            self.assertEqual(link.cost, 1.0)
            link = self.link_model.get_from_nodes(
                "192.168.0.10", "192.168.0.20", topology
            )
            self.assertIsNotNone(link)
            self.assertEqual(link.status, "up")
            self.assertEqual(link.cost, 1.1)

        with freeze_time() as frozen_time:
            self.node_model.objects.all().delete()
            t = self._set_receive(expiration_time=1)
            network1 = self._load("static/netjson-1-link.json")
            network2 = self._load("static/split-network.json")
            t.receive(network1)
            t.receive(network2)
            _assert_split_topology(self, t)
            for sleep_time in [0.1, 0.25, 0.3]:
                frozen_time.tick(timedelta(seconds=sleep_time))
                t.receive(network1)
                _assert_split_topology(self, t)
                frozen_time.tick(timedelta(seconds=sleep_time))
                t.receive(network2)
                _assert_split_topology(self, t)

    def test_very_long_addresses(self):
        """
        see https://github.com/netjson/django-netjsongraph/issues/6
        """
        t = self._set_receive()
        data = self._load("static/very-long-addresses.json")
        t.receive(data)
        n = self.node_model.get_from_address("2001:4e12:452a:1:172::10", t)
        self.assertEqual(len("".join(n.addresses)), 568)

    def test_save_snapshot(self):
        t = self._set_receive()
        t.save_snapshot()
        s = t.snapshot_set.model.objects.first()
        self.assertEqual(s.data, t.json())
        self.assertEqual(s.topology, t)
        t.save_snapshot()
        s = t.snapshot_set.model.objects.first()
        self.assertFalse(s.created == s.modified)

    def test_label_addition(self):
        t = self._set_receive(parser="netdiff.OpenvpnParser")
        t.save()
        t.node_set.all().delete()
        data = self._load("static/openvpn.txt")
        t.receive(data)
        self.assertEqual(t.node_set.count(), 4)
        labels = []
        for node in t.node_set.all():
            labels.append(node.label)
        self.assertIn("Syskrack", labels)
        self.assertIn("Kali-Matera", labels)
        self.assertIn("pomezia", labels)

    def test_issue_58(self):
        self.node_model.objects.all().delete()
        self.link_model.objects.all().delete()
        t = self._set_receive()
        data = self._load("static/issue-58.json")
        t.receive(data)
        self.assertEqual(t.node_set.all().count(), 13)
        self.assertEqual(t.link_set.all().count(), 11)

    @capture_any_output()
    def test_update_added_items_regression_74_first(self):
        t = self._set_receive(parser="netdiff.OpenvpnParser")
        t.save()
        node = t.node_set.first()
        items = {"nodes": [{"id": node.netjson_id}]}
        t._update_added_items(items)

    def test_update_added_items_regression_74_second(self):
        t = self._set_receive(parser="netdiff.OpenvpnParser")
        t.save()
        items = {"nodes": [{"id": "bogus"}]}
        t._update_changed_items(items)

    def test_receive_regression(self):
        t = self._set_receive(parser="netdiff.OpenvpnParser", expiration_time=120)
        t.save()
        data = self._load("static/openvpn.txt")
        pre_existing_nodes = Node.objects.count()
        node1 = Node.objects.first()
        node2 = Node.objects.last()
        with freeze_time() as frozen_time:
            t.receive(data)
            self.assertEqual(t.node_set.count(), 4 + pre_existing_nodes)
            self.assertEqual(t.link_set.count(), 3)
            # create new link not included in the topology data
            link = self._create_link(
                source=node1, target=node2, status="up", topology=t, cost=1
            )
            self.assertEqual(link.status, "up")
            modified = link.modified
            # after 61 seconds we receive new (empty) data
            # we expect the link status to remain unchanged
            # (since expiration_time has not passed yet)
            # but we do not expect the link to be modified
            frozen_time.tick(timedelta(seconds=61))
            t.receive(data)
            link.refresh_from_db()
            self.assertEqual(link.status, "up")
            self.assertEqual(link.modified, modified)
            # hen the topology data is received again later
            # the expiration time is passed and we expect
            # the link to be flagged as down and modified
            frozen_time.tick(timedelta(seconds=61))
            t.receive(data)
            link.refresh_from_db()
            self.assertEqual(link.status, "down")
            self.assertNotEqual(link.modified, modified)

    def test_clean_disabled_organization(self):
        topology = self.topology_model.objects.first()
        topology.organization.is_active = False
        topology.organization.save(update_fields=["is_active"])
        with self.assertRaises(ValidationError):
            topology.full_clean()

    def test_cannot_move_topology_from_disabled_organization(self):
        topology = self.topology_model.objects.first()
        active_org = self._create_org(name="active")
        topology.organization.is_active = False
        topology.organization.save(update_fields=["is_active"])
        topology.organization = active_org
        with self.assertRaises(ValidationError):
            topology.full_clean()

    def test_can_move_topology_between_active_organizations(self):
        topology = self.topology_model.objects.first()
        topology.organization = self._create_org(name="active")
        topology.full_clean()
        topology.save()
        topology.refresh_from_db()
        self.assertEqual(topology.organization.name, "active")

    @mock.patch("openwisp_network_topology.base.topology.logger.info")
    def test_snapshot_skipped_disabled_organization(self, mocked_info):
        topology = self.topology_model.objects.first()
        topology.save_snapshot()
        mocked_info.assert_not_called()
        snapshot = topology.snapshot_set.get()
        original_data = snapshot.data
        original_modified = snapshot.modified
        topology.organization.is_active = False
        topology.organization.save(update_fields=["is_active"])
        topology.label = "changed"
        topology.save_snapshot()
        mocked_info.assert_called_once_with(
            "Skipped snapshot of topology %s: organization disabled", topology.pk
        )
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.data, original_data)
        self.assertEqual(snapshot.modified, original_modified)
        snapshot.delete()
        topology.save_snapshot()
        self.assertEqual(mocked_info.call_count, 2)
        self.assertEqual(topology.snapshot_set.count(), 0)

    @mock.patch("openwisp_network_topology.base.topology.handle_update_topology.delay")
    def test_update_skipped_disabled_organization(self, mocked_delay):
        topology = self.topology_model.objects.first()
        topology.organization.is_active = False
        topology.organization.save(update_fields=["is_active"])
        topology.update()
        mocked_delay.assert_not_called()

    def test_receive_skipped_disabled_organization(self):
        topology = self._set_receive()
        topology.organization.is_active = False
        topology.organization.save(update_fields=["is_active"])
        node_count = self.node_model.objects.count()
        link_count = self.link_model.objects.count()
        data = self._load("static/netjson-1-link.json")
        topology.receive(data)
        self.assertEqual(self.node_model.objects.count(), node_count)
        self.assertEqual(self.link_model.objects.count(), link_count)

    @mock.patch("openwisp_network_topology.base.topology.handle_update_topology.delay")
    def test_receive_does_not_refresh_links_with_disabled_endpoints(self, mocked_delay):
        disabled_org = self._create_org(name="disabled")
        active_org = self._create_org(name="active")
        topology = self._create_topology(
            label="shared",
            organization=None,
            strategy="receive",
            key="test",
            parser="netdiff.NetJsonParser",
            expiration_time=60,
        )
        disabled_node = self._create_node(
            topology=topology, organization=disabled_org, addresses=["10.0.0.1"]
        )
        active_node = self._create_node(
            topology=topology, organization=active_org, addresses=["10.0.0.2"]
        )
        other_node = self._create_node(
            topology=topology, organization=active_org, addresses=["10.0.0.3"]
        )
        blocked_link = self._create_link(
            topology=topology, source=disabled_node, target=active_node
        )
        active_link = self._create_link(
            topology=topology, source=active_node, target=other_node
        )
        data = topology.json()
        disabled_org.is_active = False
        disabled_org.save(update_fields=["is_active"])
        blocked_modified = blocked_link.modified
        active_modified = active_link.modified
        with freeze_time() as frozen_time:
            frozen_time.tick(timedelta(seconds=5))
            topology.receive(data)
        blocked_link.refresh_from_db()
        active_link.refresh_from_db()
        self.assertEqual(blocked_link.modified, blocked_modified)
        self.assertGreater(active_link.modified, active_modified)
        mocked_delay.assert_called_once()

    def test_handle_update_topology_skipped_disabled_organization(self):
        topology = self.topology_model.objects.first()
        topology.parser = "netdiff.NetJsonParser"
        topology.save()
        diff = topology.diff(self._load("static/netjson-1-link.json"))
        node_count = self.node_model.objects.count()
        link_count = self.link_model.objects.count()
        # organization is disabled after the diff has been calculated
        # (simulates the async race window between ``update()`` queueing
        # the task and the task actually running)
        topology.organization.is_active = False
        topology.organization.save(update_fields=["is_active"])
        handle_update_topology(topology.pk, diff)
        self.assertEqual(self.node_model.objects.count(), node_count)
        self.assertEqual(self.link_model.objects.count(), link_count)

    @capture_stdout()
    def test_shared_topology_skips_blocked_new_link(self, output):
        topology = self._create_topology(label="shared", organization=None)
        disabled_org = self._create_org(name="disabled")
        active_org = self._create_org(name="active")
        blocked_node = self._create_node(
            topology=topology, organization=disabled_org, addresses=["10.0.0.1"]
        )
        source = self._create_node(
            topology=topology, organization=active_org, addresses=["10.0.0.2"]
        )
        target = self._create_node(
            topology=topology, organization=active_org, addresses=["10.0.0.3"]
        )
        disabled_org.is_active = False
        disabled_org.save(update_fields=["is_active"])
        topology._update_added_items(
            {
                "links": [
                    {
                        "source": blocked_node.netjson_id,
                        "target": source.netjson_id,
                        "cost": 1,
                        "cost_text": "",
                        "properties": {},
                    },
                    {
                        "source": source.netjson_id,
                        "target": target.netjson_id,
                        "cost": 1,
                        "cost_text": "",
                        "properties": {},
                    },
                ]
            }
        )
        link = topology.link_set.get()
        self.assertEqual(link.source_id, source.pk)
        self.assertEqual(link.target_id, target.pk)
        self.assertIn("ValidationError", output.getvalue())

    def test_direct_save_disabled_organization(self):
        topology = self.topology_model.objects.first()
        original_label = topology.label
        topology.organization.is_active = False
        topology.organization.save(update_fields=["is_active"])

        with self.subTest("create"):
            new_topology = self.topology_model(
                label="blocked", organization=topology.organization
            )
            with self.assertRaises(ValidationError):
                new_topology.save()
            self.assertEqual(
                self.topology_model.objects.filter(pk=new_topology.pk).count(), 0
            )

        with self.subTest("update"):
            topology.label = "changed"
            with self.assertRaises(ValidationError):
                topology.save(update_fields=["label"])
            topology.refresh_from_db()
            self.assertEqual(topology.label, original_label)

    def test_create_rejects_cached_active_organization(self):
        topology = self.topology_model.objects.first()
        organization = topology.organization
        type(organization).objects.filter(pk=organization.pk).update(is_active=False)
        new_topology = self.topology_model(label="blocked", organization=organization)
        with self.assertRaises(ValidationError):
            new_topology.save()
        self.assertEqual(
            self.topology_model.objects.filter(pk=new_topology.pk).count(), 0
        )

    def test_snapshot_rejects_cached_active_organization(self):
        topology = self.topology_model.objects.first()
        organization = topology.organization
        type(organization).objects.filter(pk=organization.pk).update(is_active=False)
        count_before = topology.snapshot_set.count()
        topology.save_snapshot()
        self.assertEqual(topology.snapshot_set.count(), count_before)
        self.assertEqual(topology.json(dict=True)["type"], "NetworkGraph")

    def test_snapshot_skips_disable_during_serialization(self):
        topology = self.topology_model.objects.first()
        organization = topology.organization
        render_graph = topology.json

        def disable_during_serialization():
            type(organization).objects.filter(pk=organization.pk).update(
                is_active=False
            )
            return render_graph()

        count_before = topology.snapshot_set.count()
        with mock.patch.object(
            topology, "json", side_effect=disable_during_serialization
        ):
            topology.save_snapshot()
        self.assertEqual(topology.snapshot_set.count(), count_before)

    @mock.patch("openwisp_network_topology.base.topology.handle_update_topology.delay")
    def test_receive_skips_link_with_disabled_organization(self, mocked_delay):
        disabled_org = self._create_org(name="disabled-link-owner")
        active_org = self._create_org(name="active-link-owner")
        topology = self._create_topology(
            label="shared",
            organization=None,
            strategy="receive",
            key="test",
            parser="netdiff.NetJsonParser",
            expiration_time=60,
        )
        source = self._create_node(
            topology=topology, organization=disabled_org, addresses=["10.0.0.1"]
        )
        target = self._create_node(
            topology=topology, organization=disabled_org, addresses=["10.0.0.2"]
        )
        blocked_link = self._create_link(
            topology=topology, source=source, target=target, cost=1
        )
        active_source = self._create_node(
            topology=topology, organization=active_org, addresses=["10.0.0.3"]
        )
        active_target = self._create_node(
            topology=topology, organization=active_org, addresses=["10.0.0.4"]
        )
        active_link = self._create_link(
            topology=topology, source=active_source, target=active_target, cost=1
        )
        data = topology.json()
        source.organization = active_org
        source.save(update_fields=["organization"])
        target.organization = active_org
        target.save(update_fields=["organization"])
        disabled_org.is_active = False
        disabled_org.save(update_fields=["is_active"])
        blocked_modified = blocked_link.modified
        active_modified = active_link.modified

        with freeze_time() as frozen_time:
            frozen_time.tick(timedelta(seconds=5))
            topology.receive(data)

        blocked_link.refresh_from_db()
        active_link.refresh_from_db()
        self.assertEqual(blocked_link.modified, blocked_modified)
        self.assertGreater(active_link.modified, active_modified)
        mocked_delay.assert_called_once()
