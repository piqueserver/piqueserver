"""
test the Teams and Scores extension (0x37)
"""

from unittest.mock import Mock

from twisted.trial import unittest

from pyspades import contained, server
from pyspades.bytes import ByteReader, ByteWriter
from pyspades.constants import EXTENSION_TEAMSANDSCORES
from pyspades.team import Team


def generate(packet):
    writer = ByteWriter()
    packet.write(writer)
    return bytes(writer)


def make_protocol():
    prot = Mock()
    prot.team_class = Team
    prot.game_mode = 1  # TC: teams need no flag or base
    prot.max_score = 0
    prot.players = {}
    prot.scoreboard_teams = None
    for name in ('add_team', 'get_playing_teams', 'make_teams_packet',
                 'is_team_listed',
                 'get_target_score', '_get_scores', 'make_scores_packet',
                 'update_scores'):
        method = getattr(server.ServerProtocol, name)
        setattr(prot, name, method.__get__(prot))
    server.ServerProtocol._create_teams(prot)
    prot.team_1.initialize()
    prot.team_2.initialize()
    return prot


def make_player(player_id, kills):
    player = Mock()
    player.player_id = player_id
    player.kills = kills
    return player


class PacketTest(unittest.TestCase):
    def test_teams_bytes(self):
        packet = contained.TeamsAndScoresTeams()
        packet.listed = 1
        packet.unlisted = 1
        packet.entries = [((1, 2, 3), 'Red'), ((4, 5, 6), '')]
        self.assertEqual(
            generate(packet),
            b'\x77\x00\x01\x01' b'\x03\x02\x01Red\x00' b'\x06\x05\x04\x00')

    def test_teams_round_trip(self):
        packet = contained.TeamsAndScoresTeams()
        packet.listed = 0
        packet.unlisted = 1
        packet.entries = [((1, 2, 3), 'Players'), ((4, 5, 6), 'Zombiés 中')]
        read = contained.TeamsAndScoresTeams()
        read.read(ByteReader(generate(packet)[1:]))
        self.assertEqual((read.listed, read.unlisted), (0, 1))
        self.assertEqual(read.entries, packet.entries)

    def test_scores_bytes(self):
        packet = contained.TeamsAndScoresScores()
        packet.target = 10
        packet.teams = [(1, 3)]
        packet.players = [(7, -2), (31, 5)]
        data = generate(packet)
        self.assertEqual(
            data,
            b'\x77\x01' b'\x0a\x00\x00\x00' b'\x01\x02'
            b'\x01\x03\x00\x00\x00'
            b'\x07\xfe\xff\xff\xff' b'\x1f\x05\x00\x00\x00')
        self.assertEqual(len(data), 8 + 5 * 3)
        read = contained.TeamsAndScoresScores()
        read.read(ByteReader(data[1:]))
        self.assertEqual(read.target, 10)
        self.assertEqual(read.teams, packet.teams)
        self.assertEqual(read.players, packet.players)


class TeamsTest(unittest.TestCase):
    def test_default_sends_nothing(self):
        self.assertIsNone(make_protocol().make_teams_packet())

    def test_solo(self):
        prot = make_protocol()
        prot.scoreboard_teams = 0
        packet = prot.make_teams_packet()
        # SOLO lists team 0; the other base team is unlisted
        self.assertEqual((packet.listed, packet.unlisted), (0, 1))
        self.assertEqual(len(packet.entries), 2)

    def test_single_team(self):
        prot = make_protocol()
        prot.scoreboard_teams = 1
        packet = prot.make_teams_packet()
        self.assertEqual((packet.listed, packet.unlisted), (1, 1))

    def test_extra_team(self):
        prot = make_protocol()
        team = prot.add_team('Bots', (9, 8, 7))
        self.assertEqual(team.id, 2)
        self.assertIs(prot.teams[2], team)
        packet = prot.make_teams_packet()
        self.assertEqual((packet.listed, packet.unlisted), (2, 1))
        self.assertEqual(packet.entries[2], ((9, 8, 7), 'Bots'))
        prot.scoreboard_teams = 3
        packet = prot.make_teams_packet()
        self.assertEqual((packet.listed, packet.unlisted), (3, 0))

    def test_listed(self):
        prot = make_protocol()
        bots = prot.add_team('Bots', (9, 8, 7))
        listed = lambda: [prot.is_team_listed(team) for team in
                          (prot.team_1, prot.team_2, bots,
                           prot.team_spectator)]
        self.assertEqual(listed(), [True, True, False, False])
        prot.scoreboard_teams = 0
        self.assertEqual(listed(), [True, False, False, False])
        prot.scoreboard_teams = 1
        self.assertEqual(listed(), [True, False, False, False])
        prot.scoreboard_teams = 3
        self.assertEqual(listed(), [True, True, True, False])

    def test_too_many_listed(self):
        prot = make_protocol()
        prot.scoreboard_teams = 3
        self.assertRaises(ValueError, prot.make_teams_packet)


class ScoresTest(unittest.TestCase):
    def setUp(self):
        self.prot = make_protocol()
        self.prot.players = {0: make_player(0, 0), 5: make_player(5, 0)}

    def sent(self):
        calls = self.prot.broadcast_contained.call_args_list
        self.prot.broadcast_contained.reset_mock()
        return [call.args[0] for call in calls]

    def test_nothing_to_send(self):
        self.assertIsNone(self.prot.make_scores_packet())
        self.prot.update_scores()
        self.assertEqual(self.sent(), [])

    def test_full(self):
        self.prot.max_score = 10
        self.prot.players[5].kills = 4
        self.prot.team_2.score = 2
        packet = self.prot.make_scores_packet()
        self.assertEqual(packet.target, 10)
        self.assertEqual(packet.teams, [(1, 2)])
        self.assertEqual(packet.players, [(5, 4)])

    def test_changes_only(self):
        self.prot.players[5].kills = 4
        self.prot.update_scores()
        packet, = self.sent()
        self.assertEqual((packet.teams, packet.players), ([], [(5, 4)]))
        self.prot.update_scores()
        self.assertEqual(self.sent(), [])
        self.prot.team_1.score = 1
        self.prot.players[5].kills = 0
        self.prot.update_scores()
        packet, = self.sent()
        self.assertEqual((packet.teams, packet.players), ([(0, 1)], [(5, 0)]))

    def test_target_change_has_no_entry(self):
        self.prot.max_score = 7
        self.prot.update_scores()
        packet, = self.sent()
        self.assertEqual((packet.target, packet.teams, packet.players),
                         (7, [], []))

    def test_player_left(self):
        self.prot.players[5].kills = 4
        self.prot.update_scores()
        self.sent()
        # clients clear the score on Player Left: nothing to send, and the
        # next player with the id starts at 0 again
        del self.prot.players[5]
        self.prot.update_scores()
        self.assertEqual(self.sent(), [])
        self.prot.players[5] = make_player(5, 4)
        self.prot.update_scores()
        packet, = self.sent()
        self.assertEqual(packet.players, [(5, 4)])

    def test_only_to_clients_with_the_extension(self):
        self.prot.players[5].kills = 1
        self.prot.update_scores()
        rule = self.prot.broadcast_contained.call_args.kwargs['rule']
        with_ext, without = Mock(), Mock()
        with_ext.proto_extensions = {EXTENSION_TEAMSANDSCORES: 1}
        without.proto_extensions = {}
        self.assertTrue(rule(with_ext))
        self.assertFalse(rule(without))
