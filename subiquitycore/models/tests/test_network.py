# Copyright 2022 Canonical, Ltd.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

from unittest.mock import Mock

from subiquitycore.models.network import (
    BondConfig,
    BondParameters,
    NetworkDev,
    NetworkModel,
    StaticConfig,
)
from subiquitycore.tests import SubiTestCase
from subiquitycore.tests.parameterized import parameterized


class TestRouteManagement(SubiTestCase):
    def setUp(self):
        self.nd = NetworkDev(None, None, None)
        self.ipv4s = [
            {"to": "default", "via": "10.0.2.2"},
            {"to": "1.2.3.0/24", "via": "1.2.3.4"},
        ]
        self.ipv6s = [
            {"to": "default", "via": "1111::2222"},
            {"to": "3333::0/64", "via": "3333::4444"},
        ]
        self.nd.config = {"routes": self.ipv4s + self.ipv6s}

    def test_remove_v4(self):
        self.nd.remove_routes(4)
        expected = self.ipv6s
        self.assertEqual(expected, self.nd.config["routes"])

    def test_remove_v6(self):
        self.nd.remove_routes(6)
        expected = self.ipv4s
        self.assertEqual(expected, self.nd.config["routes"])


class TestNetworkDev(SubiTestCase):
    def setUp(self):
        self.model = Mock(get_all_netdevs=Mock(return_value=[]))

    def test_netdev_info_eth_inexistent(self):
        # LP: #2012659 - just after physically removing an Ethernet interface
        # from the system, Subiquity tries to collect information via
        # netdev_info. The code would try to dereference dev.info - but it was
        # reset to None when the interface got removed.
        # In other private reports, the same issue would occur with Wi-Fi
        # interfaces.
        nd = NetworkDev(self.model, "testdev0", "eth")
        info = nd.netdev_info()
        self.assertFalse(info.is_connected)

    def test_netdev_info_wlan_inexistent(self):
        # Just like test_netdev_info_eth_inexistent but with Wi-Fi interfaces
        # which suffer the same issue.
        nd = NetworkDev(self.model, "testdev0", "wlan")
        info = nd.netdev_info()
        self.assertIsNone(info.wlan.scan_state)
        self.assertEqual(info.wlan.visible_ssids, [])

    def test_netdev_info_bond_extract(self):
        nd = NetworkDev(self.model, "testdev0", "bond")
        bond = BondConfig(["interface"], "802.3ad", "layer3+4", "slow")
        nd.config = bond.to_config()
        info = nd.netdev_info()
        self.assertEqual(info.bond, bond)

    def test_netdev_info_static_config(self):
        # LP: #2041828 - the gateway and name servers should be reported so
        # that they are shown when editing the configuration.
        nd = NetworkDev(self.model, "testdev0", "eth")
        nd.config = {
            "addresses": ["10.0.1.15/24", "fd00::15/64"],
            "routes": [
                {"to": "default", "via": "fd00::1"},
                {"to": "default", "via": "10.0.1.1"},
            ],
            "nameservers": {
                "addresses": ["10.0.1.2", "fd00::2"],
                "search": ["example.com"],
            },
        }
        info = nd.netdev_info()
        self.assertEqual(
            StaticConfig(
                addresses=["10.0.1.15/24"],
                gateway="10.0.1.1",
                nameservers=["10.0.1.2", "fd00::2"],
                searchdomains=["example.com"],
            ),
            info.static4,
        )
        self.assertEqual(
            StaticConfig(
                addresses=["fd00::15/64"],
                gateway="fd00::1",
                nameservers=["10.0.1.2", "fd00::2"],
                searchdomains=["example.com"],
            ),
            info.static6,
        )

    def test_default_gateway(self):
        nd = NetworkDev(self.model, "testdev0", "eth")
        nd.config = {
            "routes": [
                {"to": "10.0.2.0/24", "via": "10.0.1.254"},
                {"to": "0.0.0.0/0", "via": "10.0.1.1"},
            ],
        }
        self.assertEqual("10.0.1.1", nd.default_gateway(4))
        self.assertIsNone(nd.default_gateway(6))

    def test_default_gateway__deprecated_keys(self):
        nd = NetworkDev(self.model, "testdev0", "eth")
        nd.config = {"gateway4": "10.0.1.1", "gateway6": "fd00::1"}
        self.assertEqual("10.0.1.1", nd.default_gateway(4))
        self.assertEqual("fd00::1", nd.default_gateway(6))

    def test_default_gateway__no_config(self):
        nd = NetworkDev(self.model, "testdev0", "eth")
        nd.config = None
        self.assertIsNone(nd.default_gateway(4))
        self.assertIsNone(nd.default_gateway(6))

    def test_remove_ip_network__no_nameserver(self):
        """Test remove nameservers when no static addresses remain."""
        nd = NetworkDev(self.model, "testdev0", "eth")
        nd.config = {
            "addresses": ["10.0.1.15/24", "f:db28::/32"],
            "nameservers": {
                "addresses": ["8.8.8.8", "8.4.8.4"],
                "search": ["foo", "bar"],
            },
            "routes": [{"to": "default", "via": "10.0.2.2"}],
        }
        nd.remove_ip_networks_for_version(4)
        self.assertIn("nameservers", nd.config)

        nd.remove_ip_networks_for_version(6)
        self.assertNotIn("nameservers", nd.config)

    def test_remove_ip_network__config_empty(self):
        """Test that removing ipv4 and ipv6 networks causes the config to be empty."""
        net_dev = NetworkDev(self.model, "testdev0", "eth")
        net_dev.config = {
            "dhcp6": True,
            "addresses": ["10.0.1.15/24"],
            "nameservers": {
                "addresses": ["8.8.8.8", "8.4.8.4"],
                "search": ["foo", "bar"],
            },
            "routes": [{"to": "default", "via": "10.0.2.2"}],
        }
        net_dev.remove_ip_networks_for_version(4)
        net_dev.remove_ip_networks_for_version(6)
        self.assertEqual(net_dev.config, {})


class TestNewVlan(SubiTestCase):
    def setUp(self):
        self.model = NetworkModel("subiquity")

    def test_default_name(self):
        dev = self.model.new_vlan("eth0", 100)
        self.assertEqual("eth0.100", dev.name)
        self.assertEqual({"link": "eth0", "id": 100}, dev.config)
        self.assertIs(dev, self.model.get_netdev_by_name("eth0.100"))

    def test_custom_name(self):
        dev = self.model.new_vlan("enp175s0f0np0", 1606, "vlan1606")
        self.assertEqual("vlan1606", dev.name)
        self.assertEqual({"link": "enp175s0f0np0", "id": 1606}, dev.config)
        self.assertIs(dev, self.model.get_netdev_by_name("vlan1606"))


class TestBondConfig(SubiTestCase):
    @parameterized.expand(
        [
            (mode, ["interface"], mode, "transmit", "lacp")
            for mode in BondParameters.modes
        ]
    )
    def test_to_config(self, name, interfaces, mode, transmit, lacp):
        bond = BondConfig(interfaces, mode, transmit, lacp)
        config = bond.to_config()
        params = config["parameters"]
        self.assertEqual(config["interfaces"], interfaces)
        self.assertEqual(params["mode"], mode)
        if mode in BondParameters.supports_xmit_hash_policy:
            self.assertIn(
                "transmit-hash-policy", params
            )  # redundant but helpful error message
            self.assertEqual(params["transmit-hash-policy"], transmit)
        else:
            self.assertNotIn("transmit-hash-policy", params)
        if mode in BondParameters.supports_lacp_rate:
            self.assertIn("lacp-rate", params)  # redundant but helpful error message
            self.assertEqual(params["lacp-rate"], lacp)
        else:
            self.assertNotIn("lacp-rate", params)


class TestIPoIB(SubiTestCase):
    def setUp(self):
        self.model = NetworkModel("subiquity")

    def add_dev(self, name, typ, config=None):
        dev = NetworkDev(self.model, name, typ)
        dev.config = config
        self.model.devices_by_name[name] = dev
        return dev

    @parameterized.expand([("ib",), ("ibchild",)])
    def test_render_unconfigured_ipoib(self, typ):
        # IPoIB links used to crash render_config with a KeyError even
        # when they were not configured.
        self.add_dev("ibP2s2", typ)
        config = self.model.render_config()
        self.assertEqual({}, config["network"].get("ethernets", {}))

    @parameterized.expand([("ib",), ("ibchild",)])
    def test_render_configured_ipoib(self, typ):
        self.add_dev("ibP2s2", typ, {"dhcp4": True})
        config = self.model.render_config()
        self.assertEqual({"ibP2s2": {"dhcp4": True}}, config["network"]["ethernets"])

    def test_render_unknown_type_skipped(self):
        self.add_dev("ens3", "eth", {"dhcp4": True})
        self.add_dev("weird0", "unknown-type", {"dhcp4": True})
        with self.assertLogs("subiquitycore.models.network", "WARNING"):
            config = self.model.render_config()
        self.assertEqual({"ens3": {"dhcp4": True}}, config["network"]["ethernets"])
        self.assertNotIn("weird0", str(config))

    @parameterized.expand([("ib", True), ("ib", False), ("ibchild", False)])
    def test_netdev_info_ipoib_link_state(self, typ, connected):
        dev = self.add_dev("ibP2s2", typ)
        dev.info = Mock(is_connected=connected, addresses={})
        self.assertEqual(connected, dev.netdev_info().is_connected)

    def test_netdev_info_ipoib_inexistent(self):
        dev = self.add_dev("ibP2s2", "ib")
        self.assertFalse(dev.netdev_info().is_connected)
