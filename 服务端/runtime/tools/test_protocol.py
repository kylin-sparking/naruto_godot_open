"""The wire protocol, byte for byte: what the server sends for a movement is exactly what the client reads back out of it, and the packet codec round-trips."""
import os
import struct
import subprocess
import sys
import unittest
from pathlib import Path

import protocol

STAND, JUMP, WALK, LADDER, ROPE, ALERT, SIT0, SIT1 = 1, 2, 3, 4, 5, 6, 7, 8
RIGHT, LEFT = 0, 1


def move_fields(*, x=100, y=200, velocity_x=0, velocity_y=0, flag=2, action=STAND, facing=None):
    fields = ["187", "0", "42", "0", "0", str(x), str(y), str(velocity_x), str(velocity_y), str(flag), str(action), "180", "9"]
    if facing is not None:
        fields.append(str(facing))
    return fields


def client_reads(fields):
    return protocol.unpack_move_player_body(protocol.move_player_body(fields))


class MovementStatusTests(unittest.TestCase):
    def test_every_action_and_facing_survives_the_status_byte(self):
        for action in range(1, 15):
            for facing in (RIGHT, LEFT):
                self.assertEqual(protocol.split_movement_status(protocol.movement_status(action, facing)), (action, facing))

    def test_an_action_the_client_has_no_art_for_becomes_standing(self):
        self.assertEqual(protocol.split_movement_status(protocol.movement_status(99, LEFT)), (STAND, LEFT))


class MovePlayerBodyTests(unittest.TestCase):
    def test_walking_left_is_read_as_walking_left_and_not_as_sitting(self):
        read = client_reads(move_fields(velocity_x=-130, action=WALK, facing=LEFT))
        self.assertEqual((read["action"], read["facing"]), (WALK, LEFT))

    def test_walking_right_is_read_as_walking_right_and_not_as_alert(self):
        read = client_reads(move_fields(velocity_x=130, action=WALK, facing=RIGHT))
        self.assertEqual((read["action"], read["facing"]), (WALK, RIGHT))

    def test_standing_and_facing_left_keeps_the_facing(self):
        read = client_reads(move_fields(action=STAND, facing=LEFT))
        self.assertEqual((read["action"], read["facing"]), (STAND, LEFT))

    def test_a_ladder_climb_is_a_ladder_and_not_a_sit(self):
        read = client_reads(move_fields(velocity_y=-360, flag=3, action=LADDER, facing=RIGHT))
        self.assertEqual((read["action"], read["flag"]), (LADDER, 3))

    def test_without_a_facing_field_the_direction_of_the_x_velocity_decides(self):
        self.assertEqual(client_reads(move_fields(velocity_x=-5, action=WALK))["facing"], LEFT)
        self.assertEqual(client_reads(move_fields(velocity_x=5, action=WALK))["facing"], RIGHT)

    def test_position_velocity_duration_and_foothold_are_carried_unchanged(self):
        read = client_reads(move_fields(x=-12, y=345, velocity_x=-130, velocity_y=7, action=WALK, facing=LEFT))
        self.assertEqual(
            (read["characterId"], read["x"], read["y"], read["velocityX"], read["velocityY"], read["durationMs"], read["foothold"]),
            (42, -12, 345, -130, 7, 180, 9),
        )

    def test_a_plain_position_command_is_five_fields_long_and_an_unknown_command_has_no_form(self):
        self.assertEqual(protocol.move_player_body(["187", "1", "42", "0", "0", "10", "20"]), struct.pack("<Bihh", 1, 42, 10, 20))
        self.assertIsNone(protocol.move_player_body(["187", "7", "42", "0", "0", "10", "20"]))


class MovementListTests(unittest.TestCase):
    @staticmethod
    def absolute_fragment(x, y, status):
        return bytes([0]) + struct.pack("<hh", x, y) + bytes(6) + bytes([status]) + bytes(4)

    def test_the_last_point_and_status_of_a_list_are_read(self):
        payload = bytes(4) + bytes([2]) + self.absolute_fragment(1, 2, 3) + self.absolute_fragment(-40, 500, protocol.movement_status(WALK, LEFT))
        fields, end = protocol.decode_movement_list(payload, 0, 0)
        self.assertEqual((fields[0], fields[1], protocol.split_movement_status(fields[2]), fields[8], end), (-40, 500, (WALK, LEFT), 0, len(payload)))

    def test_an_empty_list_keeps_the_point_it_started_from(self):
        fields, end = protocol.decode_movement_list(bytes(4) + bytes([0]), 7, 8)
        self.assertEqual((fields[0], fields[1], end), (7, 8, 5))

    def test_a_cut_off_fragment_and_an_unknown_type_are_refused(self):
        with self.assertRaises(ValueError):
            protocol.decode_movement_list(bytes(4) + bytes([1]) + self.absolute_fragment(1, 2, 3)[:9], 0, 0)
        with self.assertRaises(ValueError):
            protocol.decode_movement_list(bytes(4) + bytes([1]) + bytes([9]) * 16, 0, 0)


class PacketCodecTests(unittest.TestCase):
    def test_a_client_packet_comes_back_as_the_opcode_and_text_it_was_built_from(self):
        packet = protocol.build_amf3_client_packet(int(protocol.ClientOpcode.MOVE_PLAYER), "12:34:abc")
        self.assertEqual(protocol.parse_client_opcode(packet), (int(protocol.ClientOpcode.MOVE_PLAYER), "12:34:abc"))

    def test_the_length_prefix_is_stripped_only_when_it_matches(self):
        body = b"\x01\x02\x03"
        self.assertEqual(protocol.strip_length_prefix(struct.pack(">I", 3) + body), body)
        self.assertEqual(protocol.strip_length_prefix(struct.pack(">I", 9) + body), struct.pack(">I", 9) + body)

    def test_the_xor_cipher_undoes_itself(self):
        self.assertEqual(protocol.xor_crypt(protocol.xor_crypt("MOVE_PLAYER:0:42")), "MOVE_PLAYER:0:42")

    def test_the_opcode_tables_have_no_two_names_for_one_number_by_accident(self):
        for table in (protocol.ClientOpcode, protocol.ServerOpcode):
            self.assertEqual(len(set(table.__members__)), len(table.__members__))


class ServerPacketRegistryTests(unittest.TestCase):
    """A native packet is one function and one registration: the server's send path does not change."""

    def setUp(self):
        self.registered_before = dict(protocol.SERVER_PACKET_ENCODERS)

    def tearDown(self):
        protocol.SERVER_PACKET_ENCODERS.clear()
        protocol.SERVER_PACKET_ENCODERS.update(self.registered_before)

    def test_the_movement_packet_is_found_through_the_registry(self):
        fields = move_fields(velocity_x=-130, action=WALK, facing=LEFT)
        self.assertEqual(protocol.encode_server_packet(int(protocol.ServerOpcode.MOVE_PLAYER), fields), (True, protocol.move_player_body(fields)))

    def test_a_new_packet_is_added_by_registering_an_encoder(self):
        opcode = protocol.ServerOpcode.PLAYER_HP
        protocol.SERVER_PACKET_ENCODERS.pop(int(opcode), None)

        @protocol.server_packet(opcode, min_fields=2)
        def hp_body(fields):
            return struct.pack("<i", int(fields[1]))

        self.assertEqual(protocol.encode_server_packet(int(opcode), [str(int(opcode)), "250"]), (True, struct.pack("<i", 250)))

    def test_a_packet_with_too_few_fields_or_no_encoder_is_left_to_the_caller(self):
        self.assertEqual(protocol.encode_server_packet(int(protocol.ServerOpcode.MOVE_PLAYER), ["187", "0"]), (False, None))
        protocol.SERVER_PACKET_ENCODERS.pop(int(protocol.ServerOpcode.PLAYER_HP), None)
        self.assertEqual(protocol.encode_server_packet(int(protocol.ServerOpcode.PLAYER_HP), ["1", "2", "3", "4"]), (False, None))

    def test_a_form_the_native_client_has_no_packet_for_is_handled_with_no_body(self):
        self.assertEqual(protocol.encode_server_packet(int(protocol.ServerOpcode.MOVE_PLAYER), ["187", "7", "42", "0", "0", "10", "20"]), (True, None))

    def test_one_opcode_cannot_be_given_two_encoders(self):
        with self.assertRaises(ValueError):
            protocol.server_packet(protocol.ServerOpcode.MOVE_PLAYER)(lambda fields: b"")


class StandsAloneTests(unittest.TestCase):
    def test_the_module_loads_without_the_server_or_the_game_data(self):
        code = "import sys; sys.path.insert(0, '.'); import protocol; sys.exit(1 if {'fake_flash_server', 'game_data_catalog'} & set(sys.modules) else 0)"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("NARUTO", "PICTO"))}
        self.assertEqual(subprocess.run([sys.executable, "-c", code], cwd=str(Path(__file__).resolve().parent), env=env, timeout=120).returncode, 0)

    def test_the_server_uses_the_one_definition(self):
        import fake_flash_server
        self.assertIs(fake_flash_server.ServerOpcode, protocol.ServerOpcode)
        self.assertIs(fake_flash_server.move_player_body, protocol.move_player_body)


if __name__ == "__main__":
    unittest.main()
