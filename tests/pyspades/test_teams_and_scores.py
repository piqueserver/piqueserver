"""
test the Teams and Scores extension (0x37)
"""

from unittest.mock import Mock, patch

from twisted.internet import task
from twisted.trial import unittest

import piqueserver.player
import piqueserver.server
from pyspades import contained, player, server, world
from pyspades.bytes import ByteReader, ByteWriter
from pyspades.common import Vertex3
from pyspades.constants import (CHAT_ALL, CTF_MODE, EXTENSION_CHATTYPE,
                                EXTENSION_TEAMSANDSCORES)
from pyspades.types import IDPool
from pyspades.vxl import VXLData

EXT_PACKET = 0x77
TEAMS = (EXT_PACKET, 0)
SCORES = (EXT_PACKET, 1)
NOTICE = player.HOLD_NOTICE.format('Teams and Scores')


def generate(packet):
    writer = ByteWriter()
    packet.write(writer)
    return bytes(writer)


def FakeMap():
    """an empty map"""
    return VXLData()


class FakeMapData:
    """a map that goes out in one call to send_map"""

    def __init__(self):
        self.chunks = 1

    def get_size(self):
        return 5

    def data_left(self):
        return self.chunks > 0

    def read(self, size):
        self.chunks -= 1
        return b'chunk'

    def get_child(self):
        return FakeMapData()


class FakePeer:
    reliableDataInTransit = 0

    def __init__(self, version):
        self.address = Mock(host=1, port=2)
        self.eventData = version
        self.sent = []

    def send(self, channel, packet):
        self.sent.append(bytes(packet.data))

    def disconnect_later(self, data):
        pass

    def take(self):
        """what was sent since the last call, as packets"""
        sent, self.sent = self.sent, []
        return sent


def ids(packets):
    """the packet ids, with the sub id for the extension's packets"""
    return [(data[0], data[1]) if data[0] == EXT_PACKET else data[0]
            for data in packets]


class Protocol(server.ServerProtocol):
    """a ServerProtocol with no network host and no update loop"""
    master_hosts = []
    game_mode = CTF_MODE
    max_score = 0
    rubberband_distance = None
    max_connections_per_ip = 0
    friendly_fire_on_grief = False
    available_proto_extensions = ((EXTENSION_TEAMSANDSCORES, 1),)

    def __init__(self):
        self.connections = {}
        self.clients = {}
        self.entities = []
        self.players = {}
        self.player_ids = IDPool(stop=255)
        self._create_teams()
        self._create_extension_holds()
        self.world = world.World()
        self.master_pool = Mock()
        self.pos_table = [(0, 0, 0)]
        self.set_map(FakeMap())


class FeatureProtocol(Protocol):
    """enough of piqueserver's protocol for FeatureConnection"""
    connection_class = piqueserver.player.FeatureConnection
    team_class = piqueserver.server.FeatureTeam
    motd = None
    everyone_is_admin = False
    command_limit_size = 4
    command_limit_time = 5
    teamswitch_interval = 0
    balanced_teams = 0
    killing = True
    building = True
    god_blocks = None

    def is_indestructable(self, x, y, z):
        return False
    irc_say = Mock()
    map_info = Mock(get_spawn_location=None, get_entity_location=None)


class ProtocolTestCase(unittest.TestCase):
    protocol_class = Protocol

    def setUp(self):
        # no real timers: respawns and the notice run on this clock
        self.clock = task.Clock()
        for module in (player, piqueserver.player):
            patcher = patch.object(module, 'reactor', self.clock)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(server, 'ProgressiveMapGenerator',
                               lambda *arg, **kw: FakeMapData())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.prot = self.protocol_class()

    def set_map(self):
        self.prot.set_map(FakeMap())

    def connect(self, extension=True, local=False):
        """a connection that was sent Map Start and the first chunks"""
        peer = FakePeer(self.prot.version)
        conn = self.prot.connection_class(self.prot, peer)
        conn.local = local
        self.prot.connections[peer] = conn
        conn._send_connection_data()
        conn.send_map(FakeMapData())
        if extension:
            self.negotiate(conn)
        return conn

    def negotiate(self, conn, version=1):
        ext_info = contained.ProtocolExtensionInfo()
        ext_info.extensions = [(EXTENSION_TEAMSANDSCORES, version)]
        conn.on_ext_info_received(ext_info)

    def load(self, conn):
        """finish the map transfer; returns what it flushed"""
        conn.peer.take()
        conn.continue_map_transfer()
        self.assertIsNone(conn.map_data)
        return conn.peer.take()

    def request(self, conn, team_id, name='Deuce'):
        """the client asks for a team, as it does from its team menu"""
        if conn.name is None:
            packet = contained.ExistingPlayer()
            packet.name = name
            packet.weapon = 0
        else:
            packet = contained.ChangeTeam()
        packet.team = team_id
        if conn.name is None:
            conn.on_new_player_recieved(packet)
        else:
            conn.on_team_change_recieved(packet)

    def join(self, team_id, name='Deuce', extension=True, local=False):
        """a connection that loaded the map and asked for a team"""
        conn = self.connect(extension, local)
        self.load(conn)
        self.request(conn, team_id, name)
        conn.peer.take()
        return conn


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


class TeamsTest(ProtocolTestCase):
    def layout(self):
        packet = self.prot.make_teams_packet()
        return packet and (packet.listed, packet.unlisted,
                           len(packet.entries))

    def listed(self):
        return [self.prot.is_team_listed(team)
                for team in sorted(self.prot.teams.values(),
                                   key=lambda team: team.id % 256)]

    def test_default_sends_nothing(self):
        self.assertIsNone(self.prot.make_teams_packet())
        self.assertFalse(self.prot.solo)
        self.assertFalse(self.prot.teams_need_extension)

    def test_explicit_two_sends_nothing(self):
        self.prot.scoreboard_teams = 2
        self.set_map()
        self.assertIsNone(self.prot.make_teams_packet())
        self.assertFalse(self.prot.teams_need_extension)

    def test_before_the_first_map(self):
        prot = Mock()
        prot.team_class = self.prot.team_class
        prot.scoreboard_teams = 0
        server.ServerProtocol._create_teams(prot)
        self.assertIsNone(server.ServerProtocol.make_teams_packet(prot))
        self.assertTrue(
            server.ServerProtocol.is_team_listed(prot, prot.team_2))

    def test_solo(self):
        self.prot.scoreboard_teams = 0
        self.set_map()
        # SOLO lists team 0; the other base team is unlisted
        self.assertEqual(self.layout(), (0, 1, 2))
        self.assertEqual(self.listed(), [True, False, False])
        self.assertTrue(self.prot.solo)
        self.assertTrue(self.prot.teams_need_extension)

    def test_single_team(self):
        self.prot.scoreboard_teams = 1
        self.set_map()
        self.assertEqual(self.layout(), (1, 1, 2))
        self.assertEqual(self.listed(), [True, False, False])
        self.assertFalse(self.prot.teams_need_extension)

    def test_extra_team(self):
        team = self.prot.add_team('Bots', (9, 8, 7))
        self.assertEqual(team.id, 2)
        self.assertIs(self.prot.teams[2], team)
        self.set_map()
        packet = self.prot.make_teams_packet()
        self.assertEqual((packet.listed, packet.unlisted), (2, 1))
        self.assertEqual(packet.entries[2], ((9, 8, 7), 'Bots'))
        self.assertEqual(self.listed(), [True, True, False, False])
        self.assertTrue(self.prot.teams_need_extension)
        self.prot.scoreboard_teams = 3
        self.set_map()
        self.assertEqual(self.layout(), (3, 0, 3))
        self.assertEqual(self.listed(), [True, True, True, False])

    def test_fixed_until_the_next_map(self):
        self.prot.scoreboard_teams = 0
        team = self.prot.add_team('Bots', (9, 8, 7))
        self.prot.team_1.name = 'Renamed'
        # nothing of it applies to the map being played
        self.assertIsNone(self.prot.make_teams_packet())
        self.assertEqual(self.listed(), [True, True, False, False])
        self.assertFalse(self.prot.solo)
        self.assertFalse(self.prot.teams_need_extension)
        conn = self.join(team.id)
        self.assertIs(conn.team, self.prot.team_spectator)
        self.set_map()
        packet = self.prot.make_teams_packet()
        self.assertEqual((packet.listed, packet.unlisted), (0, 2))
        self.assertEqual(packet.entries[0][1], 'Renamed')
        self.assertEqual(self.listed(), [True, False, False, False])
        self.assertTrue(self.prot.solo)

    def test_too_many_listed_is_clamped(self):
        self.prot.scoreboard_teams = 3
        self.set_map()
        # the two teams there are, both listed: the defaults
        self.assertIsNone(self.prot.make_teams_packet())
        self.prot.add_team('Bots', (9, 8, 7))
        self.prot.scoreboard_teams = 200
        self.set_map()
        self.assertEqual(self.layout(), (3, 0, 3))
        self.prot.scoreboard_teams = -4
        self.set_map()
        self.assertEqual(self.layout(), (0, 2, 3))
        self.prot.scoreboard_teams = 'many'
        self.set_map()
        self.assertEqual(self.layout(), (2, 1, 3))

    def test_wrong_count_does_not_stop_a_join(self):
        self.prot.scoreboard_teams = 3
        self.set_map()
        conn = self.connect()
        self.assertEqual(ids(self.load(conn)), [15])
        self.assertIsNone(conn.saved_loaders)

    def test_team_limit(self):
        self.prot.extra_teams = [None] * 251
        self.prot.add_team('Last', (0, 0, 0))
        self.assertRaises(ValueError, self.prot.add_team, 'More', (0, 0, 0))


class ScoresTest(ProtocolTestCase):
    def setUp(self):
        super().setUp()
        self.first = self.join(0, 'first')
        self.second = self.join(1, 'second')
        self.assertEqual(self.prot.make_scores_packet(), None)
        self.first.peer.take()

    def sent(self, conn=None):
        packets = (conn or self.first).peer.take()
        loaded = []
        for data in packets:
            if (data[0], data[1]) != SCORES:
                continue
            packet = contained.TeamsAndScoresScores()
            packet.read(ByteReader(data[1:]))
            loaded.append(packet)
        return loaded

    def test_nothing_to_send(self):
        self.prot.update_scores()
        self.assertEqual(self.sent(), [])

    def test_full(self):
        self.prot.max_score = 10
        self.second.kills = 4
        self.prot.team_2.score = 2
        packet = self.prot.make_scores_packet()
        self.assertEqual(packet.target, 10)
        self.assertEqual(packet.teams, [(1, 2)])
        self.assertEqual(packet.players, [(1, 4)])

    def test_changes_only(self):
        self.second.kills = 4
        self.prot.update_scores()
        packet, = self.sent()
        self.assertEqual((packet.teams, packet.players), ([], [(1, 4)]))
        self.prot.update_scores()
        self.assertEqual(self.sent(), [])
        self.prot.team_1.score = 1
        self.second.kills = 0
        self.prot.update_scores()
        packet, = self.sent()
        self.assertEqual((packet.teams, packet.players), ([(0, 1)], [(1, 0)]))

    def test_target_change_has_no_entry(self):
        self.prot.max_score = 7
        self.prot.update_scores()
        packet, = self.sent()
        self.assertEqual((packet.target, packet.teams, packet.players),
                         (7, [], []))

    def test_player_left(self):
        self.second.kills = 4
        self.prot.update_scores()
        self.sent()
        # clients clear the score on Player Left: nothing to send, and the
        # next player with the id starts at 0 again
        self.second.disconnect()
        self.prot.update_scores()
        self.assertEqual(self.sent(), [])
        again = self.join(1, 'again')
        self.assertEqual(again.player_id, 1)
        again.kills = 4
        self.first.peer.take()
        self.prot.update_scores()
        packet, = self.sent()
        self.assertEqual(packet.players, [(1, 4)])

    def test_only_to_clients_with_the_extension(self):
        without = self.join(0, 'old', extension=False)
        self.second.kills = 1
        self.prot.update_scores()
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.sent(without), [])
        self.assertNotIn(EXT_PACKET, ids(without.peer.take()))

    def test_clamped(self):
        self.prot.max_score = 2 ** 40
        self.first.kills = 2 ** 40
        self.second.kills = -2 ** 40
        self.prot.team_1.score = 3.9
        self.prot.team_2.score = 'three'
        packet = self.prot.make_scores_packet()
        self.assertEqual(packet.target, 0xFFFFFFFF)
        self.assertEqual(packet.players,
                         [(0, 0x7FFFFFFF), (1, -0x80000000)])
        self.assertEqual(packet.teams, [(0, 3)])
        read = contained.TeamsAndScoresScores()
        read.read(ByteReader(generate(packet)[1:]))
        self.assertEqual(read.target, 0xFFFFFFFF)
        self.assertEqual(read.players, packet.players)
        # and through the update loop's path
        self.prot.update_scores()
        self.assertEqual(self.sent()[0].players, packet.players)

    def test_not_numbers(self):
        self.prot.max_score = -3
        self.first.kills = None
        self.second.kills = float('nan')
        self.prot.team_1.score = float('inf')
        self.prot.team_2.score = None
        self.assertIsNone(self.prot.make_scores_packet())
        self.prot.max_score = None
        self.assertEqual(self.prot.get_target_score(), 0)

    def test_reset_when_a_map_is_set(self):
        self.prot.max_score = 5
        self.second.kills = 4
        self.prot.update_scores()
        self.assertNotEqual(self.prot._sent_scores, ({}, {}, 0))
        self.set_map()
        # clients cleared it all on Map Start, with no tick in between
        self.assertEqual(self.prot._sent_scores, ({}, {}, 0))


class SequenceTest(ProtocolTestCase):
    def setUp(self):
        super().setUp()
        self.prot.add_team('Bots', (9, 8, 7))
        self.set_map()
        self.other = self.join(1, 'other')
        self.other.kills = 3

    def test_order(self):
        conn = self.connect()
        self.assertEqual(ids(conn.peer.take()), [18, 19])
        # saved while the map loads: it goes after State Data
        fog = contained.FogColor()
        fog.color = 0
        self.prot.broadcast_contained(fog, save=True)
        self.prot.update_scores()
        # Teams, Existing Player, State Data, what was saved, then Scores
        self.assertEqual(ids(self.load(conn)), [TEAMS, 9, 15, 27, SCORES])
        self.assertIsNone(conn.saved_loaders)

    def test_scores_carry_the_target(self):
        self.other.kills = 0
        self.prot.max_score = 10
        conn = self.connect()
        flushed = self.load(conn)
        self.assertEqual(ids(flushed), [TEAMS, 9, 15, SCORES])
        # CTF State's capture limit is ignored: the target is sent
        self.assertEqual(flushed[-1], b'\x77\x01\x0a\x00\x00\x00\x00\x00')

    def test_defaults_send_neither(self):
        self.prot.extra_teams = []
        self.set_map()
        conn = self.connect()
        self.assertEqual(ids(self.load(conn)), [15])

    def test_after_a_map_change(self):
        conn = self.join(0, 'mine')
        self.prot.max_score = 4
        self.set_map()
        self.assertEqual(ids(conn.peer.take()), [18, 19])
        # the intel and bases move with the map: Move Object
        self.assertEqual(ids(self.load(conn)),
                         [TEAMS, 15, 11, 11, 11, 11, SCORES])

    def test_a_failure_keeps_the_saved_loaders(self):
        self.prot.make_teams_packet = Mock(side_effect=ValueError('teams'))
        self.prot.make_scores_packet = Mock(side_effect=KeyError('scores'))
        conn = self.connect()
        self.assertEqual(ids(self.load(conn)), [9, 15])
        self.assertIsNone(conn.saved_loaders)
        self.assertEqual(len(self.flushLoggedErrors(ValueError)), 1)
        self.assertEqual(len(self.flushLoggedErrors(KeyError)), 1)

    def test_negotiated_after_the_map(self):
        self.prot.extra_teams = []
        self.prot.scoreboard_teams = 1
        self.set_map()
        other = self.join(0, 'other')
        other.kills = 3
        conn = self.connect(extension=False)
        self.assertEqual(ids(self.load(conn)), [9, 15])
        self.assertFalse(conn.is_held())
        self.negotiate(conn)
        self.assertEqual(ids(conn.peer.take()), [TEAMS, SCORES])
        # only once
        self.negotiate(conn)
        self.assertEqual(conn.peer.take(), [])

    def test_negotiated_while_loading_sends_nothing_yet(self):
        conn = self.connect(extension=False)
        conn.peer.take()
        self.negotiate(conn)
        self.assertEqual(conn.peer.take(), [])
        self.assertEqual(ids(self.load(conn)), [TEAMS, 9, 15, SCORES])


class NegotiationTest(ProtocolTestCase):
    def ext_info(self, conn, extensions):
        ext_info = contained.ProtocolExtensionInfo()
        ext_info.extensions = extensions
        conn.on_ext_info_received(ext_info)

    def test_negotiated(self):
        conn = self.connect(extension=False)
        self.assertFalse(conn.has_teams_and_scores())
        self.ext_info(conn, [(EXTENSION_CHATTYPE, 1),
                             (EXTENSION_TEAMSANDSCORES, 3)])
        self.assertTrue(conn.has_teams_and_scores())
        self.assertIn(EXTENSION_CHATTYPE, conn.proto_extensions)

    def test_version_zero(self):
        conn = self.connect(extension=False)
        self.ext_info(conn, [(EXTENSION_TEAMSANDSCORES, 0)])
        self.assertFalse(conn.has_teams_and_scores())

    def test_not_offered(self):
        self.prot.available_proto_extensions = [(EXTENSION_CHATTYPE, 1)]
        conn = self.connect()
        self.assertFalse(conn.has_teams_and_scores())
        self.assertEqual(ids(self.load(conn)), [15])

    def test_protocol_without_extensions(self):
        self.assertEqual(server.ServerProtocol.available_proto_extensions, ())
        prot = Mock()
        del prot.available_proto_extensions
        conn = player.ServerConnection(prot, FakePeer(3))
        self.negotiate(conn)
        self.assertFalse(conn.has_teams_and_scores())

    def test_first_answer_counts(self):
        conn = self.connect(extension=False)
        self.ext_info(conn, [])
        self.negotiate(conn)
        self.assertFalse(conn.has_teams_and_scores())
        conn = self.connect()
        self.ext_info(conn, [])
        self.assertTrue(conn.has_teams_and_scores())


class JoinTest(ProtocolTestCase):
    """a client is granted the spectators or a listed team"""

    def setUp(self):
        super().setUp()
        self.bots = self.prot.add_team('Bots', (9, 8, 7))
        self.set_map()

    def test_first_join(self):
        for team in (self.prot.team_1, self.prot.team_2,
                     self.prot.team_spectator):
            self.assertIs(self.join(team.id, 'a').team, team)
        self.assertIs(self.join(self.bots.id).team, self.prot.team_spectator)
        # a team with no entry
        self.assertIs(self.join(7).team, self.prot.team_spectator)

    def test_change(self):
        conn = self.join(0)
        self.request(conn, self.bots.id)
        self.assertIs(conn.team, self.prot.team_1)
        self.request(conn, 7)
        self.assertIs(conn.team, self.prot.team_1)
        self.request(conn, 1)
        self.assertIs(conn.team, self.prot.team_2)

    def test_solo(self):
        self.prot.scoreboard_teams = 0
        self.set_map()
        self.assertIs(self.join(1).team, self.prot.team_spectator)
        conn = self.join(0)
        self.assertIs(conn.team, self.prot.team_1)
        self.request(conn, 1)
        self.assertIs(conn.team, self.prot.team_1)

    def test_the_server_chooses(self):
        # a script that returns a team places the player anywhere
        conn = self.connect()
        self.load(conn)
        conn.on_team_join = lambda team: self.bots
        self.request(conn, 0)
        self.assertIs(conn.team, self.bots)
        conn = self.join(0, 'second')
        conn.on_team_join = lambda team: self.bots
        self.request(conn, 1)
        self.assertIs(conn.team, self.bots)

    def test_local_connection(self):
        bot = self.join(self.bots.id, 'bot', extension=False, local=True)
        self.assertIs(bot.team, self.bots)
        self.request(bot, 0)
        self.request(bot, self.bots.id)
        self.assertIs(bot.team, self.bots)


class FeatureJoinTest(ProtocolTestCase):
    """piqueserver's balancing and team lock keep to the listed teams"""
    protocol_class = FeatureProtocol

    def test_balance_moves_to_a_listed_team(self):
        self.prot.balanced_teams = 1
        self.join(0, 'a')
        conn = self.join(0, 'b')
        self.assertIs(conn.team, self.prot.team_2)
        self.assertIs(self.join(1, 'c').team, self.prot.team_2)
        # and on a change of team
        conn = self.join(-1, 'd')
        self.request(conn, 1)
        self.assertIs(conn.team, self.prot.team_1)

    def test_lock_moves_to_a_listed_team(self):
        self.prot.team_1.locked = True
        self.assertIs(self.join(0).team, self.prot.team_2)

    def test_no_balance_in_solo(self):
        self.prot.scoreboard_teams = 0
        self.prot.balanced_teams = 1
        self.set_map()
        for name in 'abcd':
            self.assertIs(self.join(0, name).team, self.prot.team_1)

    def test_no_balance_with_one_listed_team(self):
        self.prot.scoreboard_teams = 1
        self.prot.balanced_teams = 1
        self.set_map()
        for name in 'abc':
            self.assertIs(self.join(0, name).team, self.prot.team_1)
        spectator = self.join(-1, 'd')
        self.request(spectator, 0)
        self.assertIs(spectator.team, self.prot.team_1)

    def test_lock_in_solo(self):
        self.prot.scoreboard_teams = 0
        self.set_map()
        self.prot.team_1.locked = True
        self.assertIs(self.join(0, 'a').team, self.prot.team_spectator)
        spectator = self.join(-1, 'b')
        self.request(spectator, 0)
        self.assertIs(spectator.team, self.prot.team_spectator)
        # the unlisted team is not open either
        self.request(spectator, 1)
        self.assertIs(spectator.team, self.prot.team_spectator)


class SoloDamageTest(ProtocolTestCase):
    protocol_class = FeatureProtocol

    def setUp(self):
        super().setUp()
        self.assertFalse(self.prot.friendly_fire)

    def grenade(self, thrower):
        grenade = Mock()
        grenade.team = thrower.team
        grenade.position = Vertex3(100, 100, 30)
        grenade.get_damage = lambda position: 40
        grenade.name = 'grenade'
        thrower.grenade_exploded(grenade)

    def place(self, conn, team):
        """the server puts a player on a team, listed or not"""
        conn.set_team(team)
        self.clock.advance(60)
        self.assertEqual(conn.hp, 100)

    def test_teams(self):
        first, second = self.join(0, 'a'), self.join(0, 'b')
        enemy = self.join(1, 'c')
        self.assertTrue(first.is_teammate(second))
        self.assertFalse(first.is_teammate(enemy))
        second.hit(30, first)
        self.assertEqual(second.hp, 100)
        enemy.hit(30, first)
        self.assertEqual(enemy.hp, 70)
        self.grenade(first)
        self.assertEqual((first.hp, second.hp, enemy.hp), (60, 100, 30))

    def test_solo(self):
        self.prot.scoreboard_teams = 0
        self.set_map()
        first, second = self.join(0, 'a'), self.join(0, 'b')
        self.assertFalse(first.is_teammate(second))
        self.assertTrue(first.is_teammate(first))
        second.hit(30, first)
        self.assertEqual(second.hp, 70)
        self.grenade(first)
        self.assertEqual((first.hp, second.hp), (60, 30))
        # a kill between them is a kill like any other
        second.hit(100, first)
        self.assertIsNone(second.hp)
        self.assertEqual((first.kills, first.streak), (1, 1))
        self.assertEqual(self.prot.team_1.kills, 1)

    def test_solo_unlisted_team(self):
        self.prot.scoreboard_teams = 0
        self.set_map()
        solo = self.join(0, 'a')
        first, second = self.join(0, 'b'), self.join(0, 'c')
        self.place(first, self.prot.team_2)
        self.place(second, self.prot.team_2)
        self.assertTrue(first.is_teammate(second))
        second.hit(30, first)
        self.assertEqual(second.hp, 100)
        self.grenade(first)
        self.assertEqual((first.hp, second.hp, solo.hp), (60, 100, 60))
        solo.hit(30, first)
        self.assertEqual(solo.hp, 30)


class HoldTest(ProtocolTestCase):
    """a client without the extension on a map it cannot show"""

    def setUp(self):
        super().setUp()
        self.prot.add_team('Bots', (9, 8, 7))
        self.set_map()
        self.other = self.join(1, 'other')
        self.old = self.connect(extension=False)
        self.flushed = self.load(self.old)

    def chat(self, packets):
        messages = []
        for data in packets:
            self.assertEqual(data[0], contained.ChatMessage.id)
            message = contained.ChatMessage()
            message.read(ByteReader(data[1:]))
            messages.append(message.value)
        return messages

    def test_held(self):
        self.assertTrue(self.old.is_held())
        self.assertFalse(self.other.is_held())
        self.assertFalse(self.connect(extension=False, local=True).is_held())

    def test_not_on_two_teams(self):
        self.prot.extra_teams = []
        self.prot.scoreboard_teams = 1
        self.set_map()
        conn = self.connect(extension=False)
        self.assertEqual(ids(self.load(conn)), [15])
        self.assertFalse(conn.is_held())
        self.request(conn, 0)
        self.assertIs(conn.team, self.prot.team_1)
        self.clock.advance(60)
        self.assertNotIn(17, ids(conn.peer.take()))

    def test_solo(self):
        self.prot.extra_teams = []
        self.prot.scoreboard_teams = 0
        self.set_map()
        self.assertEqual(ids(self.old.peer.take()), [18, 19])
        self.assertEqual(ids(self.load(self.old)), [15, 17])
        self.assertTrue(self.old.is_held())
        self.request(self.old, 0)
        self.assertIs(self.old.team, self.prot.team_spectator)

    def test_sent_state_data_and_the_notice(self):
        # State Data, not the other player's Existing Player; then told
        self.assertEqual(ids(self.flushed), [15, 17])
        self.assertEqual(self.chat(self.flushed[1:]), [NOTICE])

    def test_notice_repeats(self):
        self.clock.advance(player.HOLD_NOTICE_INTERVAL - 1)
        self.assertEqual(self.old.peer.take(), [])
        self.clock.advance(1)
        self.assertEqual(self.chat(self.old.peer.take()),
                         [NOTICE])
        self.clock.pump([player.HOLD_NOTICE_INTERVAL] * 2)
        self.assertEqual(len(self.old.peer.take()), 2)

    def test_notice_stops_when_it_leaves(self):
        self.old.disconnect()
        self.assertEqual(self.clock.getDelayedCalls(), [])
        self.clock.advance(60)
        self.assertEqual(self.old.peer.take(), [])

    def test_notice_stops_when_the_map_has_two_teams(self):
        self.prot.extra_teams = []
        self.set_map()
        self.assertEqual(ids(self.load(self.old)), [15, 11, 11, 11, 11])
        self.assertFalse(self.old.is_held())
        self.clock.advance(60)
        self.assertEqual(self.old.peer.take(), [])
        self.request(self.old, 0)
        self.assertIs(self.old.team, self.prot.team_1)

    def test_kept_on_the_spectators(self):
        self.request(self.old, 0)
        self.assertIs(self.old.team, self.prot.team_spectator)
        self.assertEqual(self.old.name, 'Deuce')
        # its own Create Player, as a spectator, and nothing else
        sent = self.old.peer.take()
        self.assertEqual(ids(sent), [12, 31])
        self.assertEqual(sent[0][1], self.old.player_id)
        self.assertIsNone(self.old.world_object)
        for team_id in (0, 1, 2):
            self.request(self.old, team_id)
            self.assertIs(self.old.team, self.prot.team_spectator)
        self.assertEqual(self.old.peer.take(), [])
        # the others see it join the spectators
        self.assertIn(12, ids(self.other.peer.take()))

    def test_a_script_does_not_place_it_on_request(self):
        self.old.on_team_join = lambda team: self.prot.team_1
        self.request(self.old, 0)
        self.assertIs(self.old.team, self.prot.team_spectator)

    def test_nothing_about_another_player(self):
        self.request(self.old, 0)
        self.old.peer.take()
        self.other.peer.take()
        self.prot.update_network()
        self.assertEqual(ids(self.other.peer.take()), [2])
        self.other.kill()
        self.clock.advance(60)
        newcomer = self.join(0, 'newcomer')
        tool = contained.SetTool()
        tool.value = 1
        self.other.on_tool_change_recieved(tool)
        block = contained.BlockAction()
        block.player_id = self.other.player_id
        block.value = block.x = block.y = block.z = 1
        self.prot.broadcast_contained(block, save=True)
        newcomer.disconnect()
        self.other.kills = 5
        self.prot.update_scores()
        self.assertTrue(self.other.peer.take())
        # only the notice, again
        self.assertEqual(set(ids(self.old.peer.take())), {17})

    def test_chat(self):
        self.request(self.old, 0)
        self.old.peer.take()
        message = contained.ChatMessage()
        message.chat_type = CHAT_ALL
        message.value = 'hello'
        self.other.on_chat_message_recieved(message)
        self.assertEqual(self.old.peer.take(), [])
        # what the server says, and its own messages, reach it
        self.prot.broadcast_chat('from the server')
        self.old.send_chat('to you')
        self.prot.broadcast_chat('to all', global_message=True)
        self.assertEqual(
            self.chat(self.old.peer.take()),
            ['from the server', 'to you',
             self.prot.server_prefix + ' to all'])
        message.value = 'mine'
        self.old.on_chat_message_recieved(message)
        self.assertEqual(self.chat(self.old.peer.take()), ['mine'])
        self.assertEqual(self.chat(self.other.peer.take()[-1:]), ['mine'])

    def test_negotiates_late(self):
        self.other.kills = 3
        self.request(self.old, 0)
        newcomer = self.join(0, 'newcomer')
        self.other.kill()
        self.old.peer.take()
        self.negotiate(self.old)
        self.assertFalse(self.old.is_held())
        sent = self.old.peer.take()
        # Teams; the Existing Player it was not sent and what happened
        # since: the newcomer's Create Player, the kill; who is
        # dead now; then Scores
        self.assertEqual(ids(sent), [TEAMS, 9, 12, 16, 16, SCORES])
        self.assertEqual(sent[1][1], self.other.player_id)
        self.assertEqual(sent[2][1], newcomer.player_id)
        # no more notice, and it may play
        self.clock.advance(player.HOLD_NOTICE_INTERVAL)
        self.assertNotIn(17, ids(self.old.peer.take()))
        self.request(self.old, 0)
        self.assertIs(self.old.team, self.prot.team_1)
        self.prot.update_network()
        self.assertIn(2, ids(self.old.peer.take()))

    def test_negotiates_late_before_joining(self):
        self.negotiate(self.old)
        self.assertEqual(ids(self.old.peer.take()), [TEAMS, 9])
        self.request(self.old, 2)
        self.assertIs(self.old.team, self.prot.team_spectator)
        self.request(self.old, 1)
        self.assertIs(self.old.team, self.prot.team_2)

    def test_too_much_held_back(self):
        fog = contained.FogColor()
        fog.color = 0
        with patch.object(player, 'HOLD_BACKLOG_LIMIT', 3):
            for _ in range(5):
                self.prot.broadcast_contained(fog, save=True)
        self.assertEqual(self.old.peer.take(), [])
        self.negotiate(self.old)
        # it cannot catch up: it is made to connect again
        self.assertTrue(self.old.disconnected)
        self.assertEqual(self.old.peer.take(), [])
