"""
test the Player Limit extension (192) and the hold of a client that lacks
an extension the server requires (pyspades.ext_holds)
"""

from unittest.mock import patch

from pyspades import contained, player, server
from pyspades.bytes import ByteReader
from pyspades.constants import (CHAT_ALL, ERROR_FULL, EXTENSION_PLAYERLIMIT,
                                EXTENSION_TEAMSANDSCORES, SERVER_PLAYER_ID)
from pyspades.types import IDPool
from tests.pyspades import test_teams_and_scores as harness
from tests.pyspades.test_teams_and_scores import SCORES, TEAMS, ids

LIMIT = EXTENSION_PLAYERLIMIT
TEAMS_EXT = EXTENSION_TEAMSANDSCORES
OTHER_EXT = 0x99
WORLD_UPDATE = 2


def notice(*names):
    return player.HOLD_NOTICE.format(', '.join(names))


class Protocol(harness.Protocol):
    max_players = 64

    def __init__(self):
        self.available_proto_extensions = [(TEAMS_EXT, 1), (LIMIT, 1)]
        harness.Protocol.__init__(self)


class LimitTestCase(harness.ProtocolTestCase):
    protocol_class = Protocol

    def setUp(self):
        super().setUp()
        patcher = patch.object(player, 'ProgressiveMapGenerator',
                               lambda *arg, **kw: harness.FakeMapData())
        patcher.start()
        self.addCleanup(patcher.stop)

    def negotiate(self, conn, *extensions):
        ext_info = contained.ProtocolExtensionInfo()
        ext_info.extensions = [(ext_id, 1) for ext_id in extensions]
        conn.on_ext_info_received(ext_info)

    def connect(self, *extensions, local=False):
        """a connection that negotiated these extensions while loading"""
        conn = super().connect(extension=False, local=local)
        if extensions:
            self.negotiate(conn, *extensions)
        return conn

    def join(self, team_id, *extensions, name='Deuce', local=False):
        conn = self.connect(*extensions, local=local)
        self.load(conn)
        self.request(conn, team_id, name)
        conn.peer.take()
        return conn

    def fill(self, count, team_id=0):
        """local connections, as bots are, to take the first ids"""
        return [self.join(team_id, name='bot%d' % index, local=True)
                for index in range(count)]

    def chat(self, packets):
        messages = []
        for data in packets:
            if data[0] != contained.ChatMessage.id:
                continue
            message = contained.ChatMessage()
            message.read(ByteReader(data[1:]))
            messages.append(message.value)
        return messages

    def world_update(self, conn):
        """the entries of the World Update the connection is sent"""
        conn.peer.take()
        self.prot.update_network()
        sent = [data for data in conn.peer.take() if data[0] == WORLD_UPDATE]
        if not sent:
            return None
        self.assertEqual(len(sent), 1)
        self.assertEqual((len(sent[0]) - 1) % 24, 0)
        return (len(sent[0]) - 1) // 24


class SeatsTest(LimitTestCase):
    def test_seats(self):
        self.assertEqual(self.prot.get_max_players(), 64)
        self.prot.max_players = 300
        self.assertEqual(self.prot.get_max_players(), 255)
        self.prot.max_players = 0
        self.assertEqual(self.prot.get_max_players(), 1)
        self.prot.max_players = 20
        self.assertEqual(self.prot.get_max_players(), 20)

    def test_32_without_the_extension(self):
        # a server that does not offer it tells no client of a 33rd player
        self.prot.available_proto_extensions = [(TEAMS_EXT, 1)]
        self.assertEqual(self.prot.get_max_players(), 32)
        self.assertEqual(self.prot.extension_holds.active(), [])
        self.assertEqual(server.ServerProtocol.max_players, 32)

    def test_required_above_32_seats(self):
        self.assertEqual(
            [hold.ext_id for hold in self.prot.extension_holds.active()],
            [LIMIT])
        self.prot.max_players = 32
        self.assertEqual(self.prot.extension_holds.active(), [])

    def test_full(self):
        self.prot.max_players = 2
        conns = []
        for _ in range(3):
            peer = harness.FakePeer(self.prot.version)
            conn = self.prot.connection_class(self.prot, peer)
            self.prot.connections[peer] = conn
            conn.disconnect = lambda data=0, conn=conn: (
                setattr(conn, 'refused', data))
            conn.on_connect()
            conns.append(conn)
        self.assertEqual([getattr(conn, 'refused', None) for conn in conns],
                         [None, None, ERROR_FULL])
        self.assertEqual([conn.player_id for conn in conns], [0, 1, None])

    def test_more_than_32_connections(self):
        for _ in range(40):
            peer = harness.FakePeer(self.prot.version)
            conn = self.prot.connection_class(self.prot, peer)
            self.prot.connections[peer] = conn
            conn.on_connect()
            self.assertFalse(conn.disconnected)
        self.assertEqual(conn.player_id, 39)


class IdTest(LimitTestCase):
    def test_lowest_free_id(self):
        pool = IDPool()
        self.assertEqual([pool.pop() for _ in range(5)], [0, 1, 2, 3, 4])
        for player_id in (3, 1, 4):
            pool.put_back(player_id)
        self.assertEqual([pool.pop() for _ in range(4)], [1, 3, 4, 5])

    def test_255_is_never_given(self):
        pool = self.prot.player_ids
        given = [pool.pop() for _ in range(255)]
        self.assertEqual(given, list(range(255)))
        self.assertRaises(IndexError, pool.pop)
        pool.put_back(254)
        self.assertEqual(pool.pop(), 254)

    def test_no_id_left(self):
        for _ in range(255):
            self.prot.player_ids.pop()
        peer = harness.FakePeer(self.prot.version)
        conn = self.prot.connection_class(self.prot, peer)
        self.prot.connections[peer] = conn
        refused = []
        conn.disconnect = lambda data=0: (
            refused.append(data), setattr(conn, 'disconnected', True))
        conn.on_connect()
        self.assertEqual(refused, [ERROR_FULL])
        self.assertIsNone(conn.player_id)
        self.assertEqual(peer.take(), [])

    def test_ids_past_31(self):
        bots = self.fill(40)
        self.assertEqual([bot.player_id for bot in bots], list(range(40)))
        conn = self.join(0, LIMIT)
        self.assertEqual(conn.player_id, 40)
        self.assertIs(conn.team, self.prot.team_1)
        bots[3].disconnect()
        self.assertEqual(self.join(1, LIMIT, name='next').player_id, 3)


class WithTheExtensionTest(LimitTestCase):
    """above 32 seats, a client with Player Limit plays"""

    def setUp(self):
        super().setUp()
        self.bots = self.fill(34)

    def test_joins(self):
        conn = self.connect(LIMIT)
        flushed = self.load(conn)
        # every Existing Player, those past id 31 too, then State Data
        self.assertEqual(ids(flushed), [9] * 34 + [15])
        self.assertEqual([data[1] for data in flushed[:34]],
                         list(range(34)))
        self.assertEqual(flushed[-1][1], 34)
        self.assertFalse(conn.is_held())
        self.request(conn, 1)
        self.assertIs(conn.team, self.prot.team_2)
        self.assertEqual(self.clock.getDelayedCalls(), [])

    def test_world_update(self):
        conn = self.join(1, LIMIT)
        self.assertEqual(self.world_update(conn), 35)

    def test_scores_past_31(self):
        conn = self.join(1, LIMIT, TEAMS_EXT)
        self.bots[33].kills = 4
        conn.peer.take()
        self.prot.update_scores()
        self.assertEqual(conn.peer.take(),
                         [b'\x77\x01\x00\x00\x00\x00\x00\x01'
                          b'\x21\x04\x00\x00\x00'])

    def test_the_server_speaks_as_255(self):
        conn = self.join(1, LIMIT)
        old = self.join(-1)
        self.prot.broadcast_chat('hello', global_message=True)
        self.assertEqual(conn.peer.take()[-1][1], 255)
        # 35, but for the client that has that id itself
        self.assertEqual(old.player_id, 35)
        self.assertEqual(old.peer.take()[-1][1], 34)
        older = self.join(-1, name='older')
        self.prot.broadcast_chat('hello', global_message=True)
        self.assertEqual(older.peer.take()[-1][:2], bytes([17, 35]))


class WithoutTheExtensionTest(LimitTestCase):
    """above 32 seats, a client without Player Limit only watches"""

    def setUp(self):
        super().setUp()
        self.other = self.join(1, LIMIT, name='other')
        self.old = self.connect()
        self.flushed = self.load(self.old)

    def test_held(self):
        self.assertTrue(self.old.is_held())
        self.assertFalse(self.other.is_held())
        # State Data, not the other player's Existing Player; then told
        self.assertEqual(ids(self.flushed), [15, 17])
        self.assertEqual(self.chat(self.flushed), [notice('Player Limit')])

    def test_kept_on_the_spectators(self):
        self.request(self.old, 0)
        self.assertIs(self.old.team, self.prot.team_spectator)
        sent = self.old.peer.take()
        self.assertEqual(ids(sent), [12, 31])
        self.request(self.old, 1)
        self.assertIs(self.old.team, self.prot.team_spectator)

    def test_nothing_about_another_player(self):
        self.request(self.old, 0)
        self.old.peer.take()
        self.assertIsNone(self.world_update(self.old))
        self.assertEqual(self.world_update(self.other), 2)
        self.fill(40)
        self.other.kill()
        message = contained.ChatMessage()
        message.chat_type = CHAT_ALL
        message.value = 'hello'
        self.other.on_chat_message_recieved(message)
        self.prot.update_scores()
        self.prot.update_holds()
        self.assertIsNone(self.world_update(self.old))
        self.assertEqual(self.old.peer.take(), [])

    def test_notice_repeats(self):
        self.clock.pump([player.HOLD_NOTICE_INTERVAL] * 3)
        self.assertEqual(self.chat(self.old.peer.take()),
                         [notice('Player Limit')] * 3)

    def test_state_data_hides_the_intel_carrier(self):
        self.other.take_flag()
        self.assertIs(self.prot.team_1.flag.player, self.other)
        old = self.connect()
        state = [data for data in self.load(old) if data[0] == 15][0]
        state_data = contained.StateData(ByteReader(state[1:]))
        self.assertFalse(state_data.state.team1_has_intel)
        self.assertFalse(state_data.state.team2_has_intel)
        self.assertEqual(state_data.state.team1_flag_x,
                         state_data.state.team1_base_x)
        # a client that plays is told
        new = self.connect(LIMIT)
        state = [data for data in self.load(new) if data[0] == 15][0]
        state_data = contained.StateData(ByteReader(state[1:]))
        self.assertTrue(state_data.state.team2_has_intel)

    def test_negotiates_late(self):
        self.fill(40)
        self.other.take_flag()
        self.old.peer.take()
        self.negotiate(self.old, LIMIT)
        self.assertFalse(self.old.is_held())
        sent = self.old.peer.take()
        # the Existing Player it was not sent, then all that happened
        # since, the players past id 31 among it, and who has the intel
        self.assertEqual(ids(sent)[:3], [9, 12, 12])
        self.assertEqual(sorted(data[1] for data in sent if data[0] == 12),
                         list(range(2, 42)))
        self.assertEqual(ids(sent)[-2:], [24, 24])
        self.request(self.old, 0)
        self.assertIs(self.old.team, self.prot.team_1)
        self.assertEqual(self.world_update(self.old), 42)
        self.clock.advance(60)
        self.assertEqual(self.chat(self.old.peer.take()), [])

    def test_own_id_past_31(self):
        self.fill(40)
        old = self.connect()
        self.assertEqual(old.player_id, 42)
        flushed = self.load(old)
        self.assertEqual(ids(flushed), [15, 17])
        # it is told an id it can hold
        self.assertEqual(flushed[0][1], player.HOLD_ALIAS_ID)
        self.request(old, 0)
        self.assertIs(old.team, self.prot.team_spectator)
        sent = old.peer.take()
        self.assertEqual(ids(sent), [12, 31])
        self.assertEqual(sent[0][1], player.HOLD_ALIAS_ID)
        # the others know it by its own
        self.assertEqual(self.other.peer.take()[-1][:2], bytes([12, 42]))
        message = contained.ChatMessage()
        message.chat_type = CHAT_ALL
        message.value = 'mine'
        old.on_chat_message_recieved(message)
        self.assertEqual(old.peer.take(),
                         [bytes([17, player.HOLD_ALIAS_ID, CHAT_ALL])
                          + b'mine\x00'])
        self.assertIsNone(self.world_update(old))
        # no catching up from another id than its own: it loads again
        self.negotiate(old, LIMIT)
        self.assertTrue(old.disconnected)

    def test_waits_for_the_answer_of_a_client_that_was_asked(self):
        asked = self.connect()
        asked.client_info = {'client': 'OpenSpades'}
        asked._ext_info_sent = True
        asked.peer.take()
        asked.continue_map_transfer()
        self.assertEqual(asked.peer.take(), [])
        self.assertIsNotNone(asked.map_data)
        self.negotiate(asked, LIMIT)
        self.assertEqual(ids(self.load(asked)), [9, 15])
        self.assertFalse(asked.is_held())

    def test_does_not_wait_for_ever(self):
        asked = self.connect()
        asked.client_info = {'client': 'OpenSpades'}
        asked._ext_info_sent = True
        asked.continue_map_transfer()
        self.clock.advance(player.EXT_INFO_GRACE)
        self.assertEqual(ids(self.load(asked)), [15, 17])


class NothingChangesTest(LimitTestCase):
    """with 32 seats or fewer, a client without Player Limit plays"""

    def setUp(self):
        super().setUp()
        self.prot.max_players = 32
        self.bots = self.fill(20)

    def test_plays(self):
        old = self.connect()
        self.assertEqual(ids(self.load(old)), [9] * 20 + [15])
        self.assertFalse(old.is_held())
        self.request(old, 1)
        self.assertIs(old.team, self.prot.team_2)
        self.assertEqual(self.world_update(old), 21)
        self.bots[0].kill()
        self.assertEqual(ids(old.peer.take()), [16])
        self.clock.advance(60)
        self.assertEqual(self.chat(old.peer.take()), [])
        self.assertIsNone(old._hold_backlog)

    def test_same_packets_for_every_client(self):
        old, new = self.join(0), self.join(1, LIMIT, TEAMS_EXT, name='new')
        old.peer.take()
        self.prot.update_network()
        self.bots[1].kill()
        tool = contained.SetTool()
        tool.value = 1
        self.bots[2].on_tool_change_recieved(tool)
        self.prot.update_holds()
        sent = old.peer.take()
        self.assertEqual(ids(sent), [2, 16, 7])
        self.assertEqual(sent, new.peer.take())

    def test_the_server_speaks_as_35(self):
        old = self.join(0)
        self.prot.broadcast_chat('hello', global_message=True)
        self.assertEqual(old.peer.take()[-1][1], 35)

    def test_ids_past_31_are_kept_from_it(self):
        # local connections are not counted in the seats: with enough of
        # them an id past 31 is given out all the same
        self.bots += self.fill(14)
        old, new = self.join(0), self.join(1, LIMIT, name='new')
        self.assertEqual((old.player_id, new.player_id), (34, 35))
        self.assertEqual(self.world_update(old), 32)
        self.assertEqual(self.world_update(new), 36)
        old.peer.take()
        self.bots[33].kill()
        self.bots[3].kill()
        self.assertEqual([data[:2] for data in old.peer.take()],
                         [bytes([16, 3])])
        self.assertEqual([data[:2] for data in new.peer.take()],
                         [bytes([16, 33]), bytes([16, 3])])


class BothTest(LimitTestCase):
    """more than 32 seats and more than two teams: one hold for both"""

    def setUp(self):
        super().setUp()
        self.prot.add_team('Red', (200, 0, 0))
        self.prot.scoreboard_teams = 3
        self.set_map()
        self.other = self.join(2, LIMIT, TEAMS_EXT, name='other')
        self.other.kills = 3

    def test_with_both(self):
        self.assertIs(self.other.team, self.prot.teams[2])
        conn = self.connect(LIMIT, TEAMS_EXT)
        self.assertEqual(ids(self.load(conn)), [TEAMS, 9, 15, SCORES])

    def test_with_neither(self):
        old = self.connect()
        flushed = self.load(old)
        self.assertEqual(ids(flushed), [15, 17, 17])
        # told once, all that it lacks
        self.assertEqual(' '.join(self.chat(flushed)),
                         notice('Player Limit', 'Teams and Scores'))
        self.request(old, 0)
        self.assertIs(old.team, self.prot.team_spectator)

    def test_with_one_of_them(self):
        for extension, lacks in ((LIMIT, 'Teams and Scores'),
                                 (TEAMS_EXT, 'Player Limit')):
            conn = self.connect(extension)
            flushed = self.load(conn)
            # no Teams or Scores packet while it is held
            self.assertEqual(ids(flushed), [15, 17])
            self.assertEqual(self.chat(flushed), [notice(lacks)])
            self.request(conn, 0, name=lacks)
            self.assertIs(conn.team, self.prot.team_spectator)
            self.other.kills += 1
            conn.peer.take()
            self.prot.update_scores()
            self.assertIsNone(self.world_update(conn))
            self.assertEqual(conn.peer.take(), [])

    def test_keeps_its_id_when_it_can_hold_it(self):
        self.fill(40)
        conn = self.connect(LIMIT)
        self.assertEqual(conn.player_id, 41)
        self.assertEqual(self.load(conn)[0][1], 41)

    def test_let_go_when_the_last_requirement_ends(self):
        with_teams = self.join(0, TEAMS_EXT, name='teams')
        neither = self.join(0, name='neither')
        for conn in (with_teams, neither):
            self.assertIs(conn.team, self.prot.team_spectator)
        self.prot.max_players = 32
        self.prot.update_holds()
        # Teams, what was kept, Scores
        sent = with_teams.peer.take()
        self.assertEqual(ids(sent),
                         [TEAMS, 9, 12, SCORES])
        self.assertFalse(with_teams.is_held())
        self.request(with_teams, 2)
        self.assertIs(with_teams.team, self.prot.teams[2])
        # the other is still held, for what it still lacks
        self.assertEqual(neither.peer.take(), [])
        self.assertTrue(neither.is_held())
        self.clock.advance(player.HOLD_NOTICE_INTERVAL)
        self.assertEqual(self.chat(neither.peer.take()),
                         [notice('Teams and Scores')])


class GenericHoldTest(LimitTestCase):
    """any extension can hold the clients that lack it"""

    def setUp(self):
        super().setUp()
        self.prot.max_players = 32
        self.required = False
        self.unsafe = []
        self.prot.available_proto_extensions.append((OTHER_EXT, 1))
        self.prot.extension_holds.require_while(
            OTHER_EXT, lambda: self.required, name='Other',
            unsafe=lambda conn, data: data[0] in self.unsafe)
        self.other = self.join(1, OTHER_EXT, name='other')

    def test_not_required(self):
        old = self.join(0)
        self.assertFalse(old.is_held())
        self.assertIs(old.team, self.prot.team_1)
        self.assertEqual(self.world_update(old), 2)

    def test_required(self):
        self.required = True
        old = self.connect(LIMIT, TEAMS_EXT)
        flushed = self.load(old)
        self.assertEqual(ids(flushed), [15, 17])
        self.assertEqual(self.chat(flushed), [notice('Other')])
        self.request(old, 0)
        self.assertIs(old.team, self.prot.team_spectator)
        self.assertFalse(self.other.is_held())

    def test_held_and_let_go_during_the_game(self):
        old = self.join(0)
        self.assertIs(old.team, self.prot.team_1)
        self.required = True
        self.prot.update_holds()
        self.assertIs(old.team, self.prot.team_spectator)
        self.assertEqual(self.chat(old.peer.take()), [notice('Other')])
        self.assertIsNone(self.world_update(old))
        newcomer = self.join(1, OTHER_EXT, name='newcomer')
        self.assertEqual(old.peer.take(), [])
        self.request(old, 0)
        self.assertIs(old.team, self.prot.team_spectator)
        self.required = False
        self.prot.update_holds()
        sent = old.peer.take()
        self.assertEqual(ids(sent)[-1], 12)
        self.assertEqual(sent[-1][1], newcomer.player_id)
        self.request(old, 0)
        self.assertIs(old.team, self.prot.team_1)
        self.assertEqual(self.world_update(old), 3)
        self.clock.advance(60)
        self.assertEqual(self.chat(old.peer.take()), [])

    def test_let_go_by_the_next_packet(self):
        self.required = True
        old = self.join(0)
        newcomer = self.join(1, OTHER_EXT, name='newcomer')
        self.required = False
        # no update of the holds in between: what was kept still goes first
        self.other.kill()
        sent = old.peer.take()
        self.assertEqual(ids(sent), [9, 12, 16])
        self.assertEqual(sent[1][1], newcomer.player_id)
        self.assertFalse(old._hold_entered)

    def test_unsafe_packets(self):
        old = self.join(0)
        self.unsafe = [contained.KillAction.id]
        self.other.peer.take()
        self.other.kill()
        self.assertEqual(old.peer.take(), [])
        self.assertEqual(ids(self.other.peer.take()), [16])
        self.unsafe = []
        self.clock.advance(60)
        self.assertEqual(ids(old.peer.take()), [12])

    def test_not_offered_holds_nobody(self):
        self.prot.extension_holds.require_while(
            0x98, lambda: True, name='Never offered')
        self.assertEqual(self.prot.extension_holds.active(), [])
        self.assertFalse(self.join(0).is_held())

    def test_a_failing_requirement_holds_nobody(self):
        self.prot.extension_holds.require_while(
            OTHER_EXT, lambda: 1 / 0, name='Other')
        self.assertFalse(self.join(0).is_held())
        self.assertTrue(self.flushLoggedErrors(ZeroDivisionError))

    def test_local_connections_are_never_held(self):
        self.required = True
        bot = self.join(0, local=True)
        self.assertFalse(bot.is_held())
        self.assertIs(bot.team, self.prot.team_1)


def hand_packets():
    """one of each packet a script sends as the server"""
    set_color = contained.SetColor()
    set_color.value = 0x102030
    block_action = contained.BlockAction()
    block_action.value = 0
    block_action.x, block_action.y, block_action.z = 1, 2, 3
    block_line = contained.BlockLine()
    block_line.x1, block_line.y1, block_line.z1 = 1, 2, 3
    block_line.x2, block_line.y2, block_line.z2 = 4, 2, 3
    grenade = contained.GrenadePacket()
    grenade.value = 0.5
    grenade.position = (1.0, 2.0, 3.0)
    grenade.velocity = (0.0, 0.0, 0.0)
    return [set_color, block_action, block_line, grenade]


class ServerHandTest(LimitTestCase):
    """what a script sends as the server names 255 to a client with Player
    Limit and 32, as ever, to one without"""

    HAND = [8, 13, 14, 6]

    def send_all(self, player_id=SERVER_PLAYER_ID, **kw):
        for packet in hand_packets():
            packet.player_id = player_id
            self.prot.broadcast_contained(packet, **kw)

    def hand(self, conn):
        """the (packet id, player id) of what the connection was sent"""
        return [(data[0], data[1]) for data in conn.peer.take()
                if data[0] in self.HAND]

    def test_32_seats(self):
        self.prot.max_players = 32
        new, old = self.join(0, LIMIT), self.join(1, name='old')
        new.peer.take()
        self.send_all()
        self.assertEqual(self.hand(new), [(i, 255) for i in self.HAND])
        self.assertEqual(self.hand(old), [(i, 32) for i in self.HAND])
        self.assertEqual(new.server_player_id(), 255)
        self.assertEqual(old.server_player_id(), 32)

    def test_the_rest_of_the_packet_is_the_same(self):
        self.prot.max_players = 32
        new, old = self.join(0, LIMIT), self.join(1, name='old')
        new.peer.take()
        self.send_all()
        for with_255, with_32 in zip(new.peer.take(), old.peer.take()):
            self.assertEqual(with_255[:1] + with_255[2:],
                             with_32[:1] + with_32[2:])

    def test_sent_to_one_client(self):
        self.prot.max_players = 32
        new, old = self.join(0, LIMIT), self.join(1, name='old')
        new.peer.take()
        for packet in hand_packets():
            packet.player_id = SERVER_PLAYER_ID
            new.send_contained(packet)
            old.send_contained(packet)
        self.assertEqual(self.hand(new), [(i, 255) for i in self.HAND])
        self.assertEqual(self.hand(old), [(i, 32) for i in self.HAND])

    def test_a_script(self):
        from piqueserver.scripts import strongblock
        self.prot.max_players = 32
        new, old = self.join(0, LIMIT), self.join(1, name='old')
        new.peer.take()
        for conn in (new, old):
            strongblock.rebuild_block(conn, 1, 2, 3, (1, 2, 3))
        self.assertEqual(self.hand(new), [(13, 255), (8, 255), (13, 255)])
        self.assertEqual(self.hand(old), [(13, 32), (8, 32), (13, 32)])

    def test_saved_while_loading(self):
        self.prot.max_players = 32
        # what it speaks is known when the map is done
        new, old = self.connect(), self.connect()
        self.send_all(save=True)
        self.negotiate(new, LIMIT)
        self.assertEqual([(d[0], d[1]) for d in self.load(new)
                          if d[0] in self.HAND],
                         [(i, 255) for i in self.HAND])
        self.assertEqual([(d[0], d[1]) for d in self.load(old)
                          if d[0] in self.HAND],
                         [(i, 32) for i in self.HAND])

    def test_above_32_seats(self):
        new, old = self.join(0, LIMIT), self.join(1, name='old')
        self.assertTrue(old.is_held())
        new.peer.take()
        self.send_all(save=True)
        self.assertEqual(self.hand(new), [(i, 255) for i in self.HAND])
        # held: it is sent none of it
        self.assertEqual(old.peer.take(), [])
        # and when it is let go, the id it can take
        self.prot.max_players = 32
        self.prot.update_holds()
        self.assertEqual(self.hand(old), [(i, 32) for i in self.HAND])

    def test_255_is_not_a_high_player(self):
        self.prot.max_players = 32
        old = self.join(1)
        for packet in hand_packets():
            packet.player_id = SERVER_PLAYER_ID
            data = harness.generate(packet)
            self.assertFalse(player.names_high_player(old, data))
            self.assertIsNone(old.hold_filter(data))

    def test_a_script_that_still_sends_32(self):
        # nothing changes for it: no player has the id at 32 seats
        self.prot.max_players = 32
        new, old = self.join(0, LIMIT), self.join(1, name='old')
        new.peer.take()
        self.send_all(player_id=32)
        self.assertEqual(self.hand(new), [(i, 32) for i in self.HAND])
        self.assertEqual(self.hand(old), [(i, 32) for i in self.HAND])

    def test_a_player_with_id_32_is_not_the_server(self):
        self.prot.max_players = 32
        self.fill(33)
        new, old = self.join(0, LIMIT), self.join(1, name='old')
        new.peer.take()
        old.peer.take()
        self.send_all(player_id=32)
        self.assertEqual(self.hand(new), [(i, 32) for i in self.HAND])
        self.assertEqual(self.hand(old), [])
        self.send_all()
        self.assertEqual(self.hand(old), [(i, 32) for i in self.HAND])

    def test_local_connections(self):
        bot = self.join(0, local=True)
        self.assertEqual(bot.server_player_id(), 255)
