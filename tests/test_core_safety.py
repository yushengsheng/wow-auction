"""Offline core recovery and portable-path checks; no game or user-data access."""
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import tests.test_desktop as test_desktop
from wow_auction.bridge.memory_bridge import MemoryReader, decode_envelope
from wow_auction.bridge.winbridge import BridgeError, WindowsBridge, canonical_game_path, find_game_exe


class CoreRecoveryTests(unittest.TestCase):
    def test_deeply_malformed_optional_cache_does_not_block_connection(self):
        reader = object.__new__(MemoryReader)
        reader.identity = "fixture-process"
        reader.addresses, reader.regions, reader.anchor = [], [], None
        reader.cache_path = Mock()
        reader.cache_path.stat.return_value.st_size = 4001
        reader.cache_path.read_text.return_value = "[" * 2000 + "0" + "]" * 2000
        reader._load_cache()
        self.assertEqual((reader.addresses, reader.regions, reader.anchor), ([], [], None))

    def test_out_of_range_publication_number_rejects_only_its_frame(self):
        value = test_desktop.snapshot()
        value["telemetry"]["publishedAt"] = 10**1000
        raw = test_desktop.MemoryEnvelopeTests().frame(**value)
        self.assertIsNone(decode_envelope(raw))
        self.assertIsNotNone(decode_envelope(test_desktop.MemoryEnvelopeTests().frame()))


class PortablePathTests(unittest.TestCase):
    def game_path(self, folder="custom-client"):
        return Path(__file__).resolve().parents[1] / folder / "_forever_" / "Wow.exe"

    def test_custom_parent_name_keeps_infinite_client_suffix(self):
        path = self.game_path()
        self.assertEqual(canonical_game_path(path), os.path.normcase(str(path.resolve())))
        with self.assertRaises(BridgeError):
            canonical_game_path(path.parent.parent / "_retail_" / "Wow.exe")
        with self.assertRaises(BridgeError):
            canonical_game_path(Path("_forever_") / "Wow.exe")

    def test_discovery_uses_verified_clients_and_preserves_unique_selection(self):
        path = self.game_path()
        discover = Mock(return_value=[SimpleNamespace(executable=path)])
        with patch.dict(sys.modules, {'wow_auction.addon_installer': SimpleNamespace(discover_clients=discover)}):
            self.assertEqual(find_game_exe(), os.path.normcase(str(path.resolve())))
        discover.assert_called_once_with(for_runtime=True)

    def test_discovery_never_selects_arbitrarily_from_multiple_clients(self):
        for clients in ([], [SimpleNamespace(executable=self.game_path("one")),
                             SimpleNamespace(executable=self.game_path("two"))]):
            with self.subTest(count=len(clients)), patch.dict(sys.modules, {
                    'wow_auction.addon_installer': SimpleNamespace(discover_clients=Mock(return_value=clients))}):
                with self.assertRaises(BridgeError):
                    find_game_exe()

    def test_frozen_cache_lives_in_data_beside_executable(self):
        bridge = object.__new__(WindowsBridge)
        bridge._check_stop = Mock()
        bridge.windows = Mock(return_value=[(101, 22)])
        bridge._target, bridge._reader = None, None
        executable = Path(__file__).resolve().parents[1] / "portable-fixture" / "AuctionAssist.exe"
        with patch('wow_auction.bridge.winbridge.sys.frozen', True, create=True), patch('wow_auction.bridge.winbridge.sys.executable', str(executable)), \
                patch('wow_auction.bridge.winbridge.MemoryReader') as reader:
            self.assertEqual(bridge.assert_ready(), 101)
        reader.assert_called_once_with(22, bridge._check_stop, executable.parent / "data" / "bridge-cache.json")

    @unittest.skipUnless(os.name == "nt", "Windows bridge")
    def test_wrong_client_is_rejected_before_any_windows_input_setup(self):
        class ClientError(RuntimeError):
            pass

        inspect = Mock(side_effect=ClientError("fixture wrong client"))
        installer = SimpleNamespace(InstallerError=ClientError, inspect_client=inspect)
        with patch.dict(sys.modules, {'wow_auction.addon_installer': installer}), patch('wow_auction.bridge.winbridge.Path.is_file', return_value=True), \
                patch('wow_auction.bridge.winbridge.ctypes.WinDLL') as dll:
            with self.assertRaisesRegex(BridgeError, "fixture wrong client"):
                WindowsBridge(str(self.game_path()))
        inspect.assert_called_once_with(os.path.normcase(str(self.game_path().resolve())), for_runtime=True)
        dll.assert_not_called()


if __name__ == "__main__":
    unittest.main()
