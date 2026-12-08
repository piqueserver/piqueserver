# Copyright (c) Mathias Kaerlev 2011-2012.

# This file is part of pyspades.

# pyspades is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

# pyspades is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.

# You should have received a copy of the GNU General Public License
# along with pyspades.  If not, see <http://www.gnu.org/licenses/>.

import random
from typing import List, TypedDict
import warnings
from itertools import product
import enet
import time
import asyncio
import traceback

from pyspades.protocol import BaseProtocol
from pyspades.constants import (
    CTF_MODE, TC_MODE, GAME_VERSION, MIN_TERRITORY_COUNT, MAX_TERRITORY_COUNT,
    UPDATE_FREQUENCY, UPDATE_FPS, NETWORK_FPS, MAX_LEGACY_PLAYERS,
    MAX_PLAYERS, EXTENSION_PLAYERLIMIT, EXTENSION_TEAMSANDSCORES)
from pyspades.ext_holds import ExtensionHolds
from pyspades.types import IDPool
from pyspades.master import MasterPool
from pyspades.team import Team
from pyspades.entities import Territory
# importing tc_data is a quick hack since this file writes into it
from pyspades.player import (ServerConnection, check_nan, tc_data,
                             names_high_player, is_teams_and_scores)
from pyspades import world
from pyspades.bytes import ByteWriter
from pyspades import contained as loaders
from pyspades.common import make_color
from pyspades.mapgenerator import ProgressiveMapGenerator
from twisted.logger import Logger

log = Logger()

# Teams and Scores: team entries are ids 0 to 253, 255 being the spectators
MAX_TEAMS = 254


def clamp_score(value, low=-0x80000000, high=0x7FFFFFFF):
    """a score as the Scores packet can carry it: an integer in range, 0
    for anything that is not a number"""
    try:
        value = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return min(max(value, low), high)


NICKNAME_SPECIAL_CHARS = str.maketrans({
    '%': '',
    '#': '',
    '\r': '',
    '\n': '',
})

class MasterHostDict(TypedDict):
    host: str
    port: int

class ServerProtocol(BaseProtocol):
    connection_class = ServerConnection

    name = 'pyspades server'
    game_mode = CTF_MODE
    max_players = 32
    connections = None
    player_ids = None
    master = False
    max_score = 10
    map = None
    spade_teamkills_on_grief = False
    friendly_fire = False
    friendly_fire_time = 2
    server_prefix = '[*] '
    respawn_time = 5
    refill_interval = 20
    speedhack_detect = True
    fog_color = (128, 232, 255)
    winning_player = None
    world = None
    team_class = Team
    team1_color = (0, 0, 196)
    team2_color = (0, 196, 0)
    team1_name = 'Blue'
    team2_name = 'Green'
    spectator_name = 'Spectator'
    melee_damage = 100
    version = GAME_VERSION
    respawn_waves = False
    master_hosts: List[MasterHostDict]
    # Teams and Scores extension: how many teams the scoreboard lists. None
    # keeps the base protocol's two teams, 0 is SOLO (one list, team 0).
    # Teams past the listed ones are sent as unlisted. Teams are fixed for a
    # map: this and add_team are read when a map is set, see _latch_teams.
    scoreboard_teams = None
    # the extensions offered to clients, as (id, version) pairs
    available_proto_extensions = ()
    # what the map set last is played with, see _latch_teams
    solo = False
    teams_need_extension = False

    def __init__(self, *arg, **kw):
        # +2 to allow server->master and master->server connection since enet
        # allocates peers for both clients and hosts. this is done at
        # enet-level, not application-level, so even for masterless-servers,
        # this should not allow additional players.
        self.max_connections = (self.get_max_players()
                                + 2 * len(self.master_hosts))
        BaseProtocol.__init__(self, *arg, **kw)
        self.entities = []
        self.players = {}
        # ids 0 to 254: 255 is the server, never a player
        self.player_ids = IDPool(stop=MAX_PLAYERS)

        self._create_teams()
        self._create_extension_holds()

        self.world = world.World()
        self.master_pool = MasterPool(protocol=self)
        self.set_master()

        # safe position LUT
        #
        # Generates a LUT to check for safe positions. The slighly weird
        # sorting is used to sort by increasing distance so the nearest spots
        # get chosen first
        # product(repeat=3) is the equivalent of 3 nested for loops
        self.pos_table = list(product(range(-5, 6), repeat=3))

        self.pos_table.sort(key=lambda vec: abs(vec[0] * 1.03) +
                            abs(vec[1] * 1.02) +
                            abs(vec[2] * 1.01))

        self.last_network_update = self.world_time = time.monotonic()
        self.loop_count = 0

    def _create_teams(self):
        """create the teams
        This Method is separate to simplify unit testing
        """
        self.team_spectator = self.team_class(-1, self.spectator_name,
                                              (0, 0, 0), True, self)
        self.team_1 = self.team_class(0, self.team1_name, self.team1_color,
                                      False, self)
        self.team_2 = self.team_class(1, self.team2_name, self.team2_color,
                                      False, self)
        self.teams = {
            -1: self.team_spectator,
            0: self.team_1,
            1: self.team_2
        }
        self.team_1.other = self.team_2
        self.team_2.other = self.team_1
        self.extra_teams = []
        self._sent_scores = ({}, {}, 0)
        # until a map is set: the base protocol's two teams, both listed
        self._listed_teams = 2
        self._map_teams = [(team, team.color, team.name)
                           for team in (self.team_1, self.team_2)]
        self.solo = False
        self.teams_need_extension = False

    def _create_extension_holds(self):
        """separate, as _create_teams is, for the tests"""
        self.extension_holds = ExtensionHolds(self)
        self.register_extension_holds()

    def register_extension_holds(self):
        """the extensions a client must have, at times, to be shown the
        game: one that lacks one of them while it is required is held on
        the spectators, see pyspades.ext_holds. This is the place to add
        another; a script does the same from its protocol's __init__."""
        holds = self.extension_holds
        # a client without it holds 32 players
        holds.require_while(
            EXTENSION_PLAYERLIMIT,
            lambda: self.get_max_players() > MAX_LEGACY_PLAYERS,
            name='Player Limit', unsafe=names_high_player)
        # a client without it knows two teams, and in SOLO would take
        # every player for a teammate
        holds.require_while(
            EXTENSION_TEAMSANDSCORES,
            lambda: self.teams_need_extension,
            name='Teams and Scores', unsafe=is_teams_and_scores)

    def get_max_players(self):
        """how many players the server seats, local connections included:
        ``max_players``, up to the 255 of the Player Limit extension when
        the server offers it and to 32 when it does not"""
        try:
            seats = int(self.max_players)
        except (TypeError, ValueError):
            seats = MAX_LEGACY_PLAYERS
        limit = MAX_LEGACY_PLAYERS
        for extension in self.available_proto_extensions or ():
            if extension[0] == EXTENSION_PLAYERLIMIT:
                limit = MAX_PLAYERS
        return max(1, min(seats, limit))

    def update_holds(self):
        """hold the clients that lack an extension required now, and let
        go those that nothing holds any more"""
        holds = self.extension_holds
        if not holds.all():
            return
        active = holds.active()
        for connection in list(self.connections.values()):
            connection.update_hold(active)

    def add_team(self, name, color):
        """add a team past the base two, for clients with the Teams and
        Scores extension. It has no intel, base or territory. Teams are fixed
        for a map, so it exists for clients, and can be joined, from the next
        map set. On a map with more than two teams a client without the
        extension is kept on the spectators and told to update."""
        if 2 + len(self.extra_teams) >= MAX_TEAMS:
            raise ValueError("there are at most {} teams".format(MAX_TEAMS))
        team = self.team_class(2 + len(self.extra_teams), name, color,
                               False, self)
        team.initialize()
        self.extra_teams.append(team)
        self.teams[team.id] = team
        return team

    def get_playing_teams(self):
        """every team but the spectators, in id order"""
        return [self.team_1, self.team_2] + self.extra_teams

    def _latch_teams(self):
        """fix the teams for the map being set: how many the scoreboard
        lists, and every team with its colour and name. Clients take the
        teams once per map, so ``scoreboard_teams``, ``add_team`` and a
        team's colour or name are only read here."""
        teams = self.get_playing_teams()[:MAX_TEAMS]
        wanted = self.scoreboard_teams
        if wanted is None:
            listed = 2
        else:
            try:
                listed = int(wanted)
            except (TypeError, ValueError, OverflowError):
                listed = 2
            clamped = min(max(listed, 0), len(teams))
            if clamped != wanted:
                log.warn("scoreboard_teams is {wanted!r} with {count} teams: "
                         "listing {listed}", wanted=wanted, count=len(teams),
                         listed=clamped)
            listed = clamped
        self._listed_teams = listed
        self._map_teams = [(team, team.color, team.name) for team in teams]
        self.solo = listed == 0
        # a client without the extension knows two teams, and in SOLO would
        # take every player for a teammate
        self.teams_need_extension = len(teams) > 2 or listed == 0

    def get_map_teams(self):
        """the teams of the current map, in id order: those clients with the
        Teams and Scores extension have an entry for"""
        return [team for team, _, _ in self._map_teams]

    def is_team_listed(self, team):
        """whether the scoreboard of the current map lists the team, so a
        player may join it"""
        if team is None or team.spectator:
            return False
        teams = self._map_teams
        return (0 <= team.id < min(max(self._listed_teams, 1), len(teams))
                and teams[team.id][0] is team)

    def make_teams_packet(self):
        """the Teams packet of the Teams and Scores extension for the
        current map, or None when it has the base protocol's two listed
        teams"""
        listed = self._listed_teams
        teams = self._map_teams
        if listed == 2 and len(teams) == 2:
            return None
        packet = loaders.TeamsAndScoresTeams()
        packet.listed = listed
        packet.unlisted = len(teams) - max(listed, 1)
        packet.entries = [(color, name) for _, color, name in teams]
        return packet

    def get_target_score(self):
        """the score that wins, 0 for none"""
        return clamp_score(self.max_score, 0, 0xFFFFFFFF)

    def _get_scores(self):
        teams = {team.id: clamp_score(team.score)
                 for team in self.get_map_teams()}
        players = {player_id: clamp_score(player.kills)
                   for player_id, player in self.players.items()
                   if isinstance(player_id, int) and 0 <= player_id < 255}
        return teams, players, self.get_target_score()

    def make_scores_packet(self):
        """a Scores packet with the target and every score not at 0, or None
        when all of it is at its default"""
        teams, players, target = self._get_scores()
        packet = loaders.TeamsAndScoresScores()
        packet.target = target
        packet.teams = [item for item in teams.items() if item[1]]
        packet.players = [item for item in players.items() if item[1]]
        if not (target or packet.teams or packet.players):
            return None
        return packet

    def update_scores(self):
        """send the scores and the target that changed since the last call
        to every client with the Teams and Scores extension. Scripts change
        ``player.kills``, ``team.score`` and ``max_score`` directly, so the
        changes are found by comparing rather than hooked."""
        teams, players, target = scores = self._get_scores()
        sent_teams, sent_players, sent_target = self._sent_scores
        self._sent_scores = scores
        packet = loaders.TeamsAndScoresScores()
        packet.target = target
        # a score that was never sent, or whose player left, is 0 on clients
        packet.teams = [(team_id, score) for team_id, score in teams.items()
                        if sent_teams.get(team_id, 0) != score]
        packet.players = [(player_id, score)
                          for player_id, score in players.items()
                          if sent_players.get(player_id, 0) != score]
        if not (packet.teams or packet.players or target != sent_target):
            return
        # not saved for a client still loading the map: it gets every score
        # once the map is sent
        self.broadcast_contained(
            packet, rule=lambda player: player.has_teams_and_scores())

    @property
    def blue_team(self):
        """alias to team_1 for backwards-compatibility"""
        return self.team_1

    @property
    def green_team(self):
        """alias to team_2 for backwards-compatibility"""
        return self.team_2

    @property
    def spectator_team(self):
        """alias to team_spectator for backwards-compatibility"""
        return self.team_spectator

    def broadcast_contained(self, contained, unsequenced=False, sender=None,
                            team=None, save=False, rule=None):
        """send a Contained `Loader` to all or a selection of connected
        players

        Parameters:
            contained: the `Loader` object to send
            unsequenced: set the enet ``UNSEQUENCED`` flag on this packet
            sender: if set to a connection object, do not send this packet to
                that player, as they are the sender.
            team: if set to a team, only send the packet to that team
            save: if the player has not downloaded the map yet, save this
                packet and send it when the map transfer has completed
            rule: if set to a callable, this function is called with the player
                as parameter to determine if a given player should receive the
                packet
        """
        if unsequenced:
            flags = enet.PACKET_FLAG_UNSEQUENCED
        else:
            flags = enet.PACKET_FLAG_RELIABLE
        writer = ByteWriter()
        contained.write(writer)
        data = bytes(writer)
        packet = enet.Packet(data, flags)
        active = self.extension_holds.active()
        for player in list(self.connections.values()):
            if player is sender or player.player_id is None:
                continue
            if team is not None and player.team is not team:
                continue
            if rule is not None and not rule(player):
                continue
            if player.saved_loaders is not None:
                if save:
                    player.saved_loaders.append(data)
            elif not player.lacking_extensions():
                player.peer.send(0, packet)
            else:
                # a client held on the spectators is sent nothing about
                # another player; what a loading client would have saved
                # is kept for when nothing holds it any more
                out = player.filter_outgoing(data, active, save)
                if out is None or player.disconnected:
                    continue
                if out is not data:
                    out = enet.Packet(out, flags)
                else:
                    out = packet
                player.peer.send(0, out)

    # backwards compatability
    def send_contained(self, *args, **kwargs):
        """Deprecated: see broadcast_contained"""
        warnings.warn("use of deprecated send_contained,"
                      " use broadcast_contained instead",
                      DeprecationWarning, stacklevel=2)
        self.broadcast_contained(*args, **kwargs)

    def reset_tc(self):
        self.entities = self.get_cp_entities()
        for entity in self.entities:
            team = entity.team
            if team is None:
                entity.progress = 0.5
            else:
                team.score += 1
                entity.progress = float(team.id)
        tc_data.set_entities(self.entities)
        self.max_score = len(self.entities)

    def get_cp_entities(self):
        # cool algorithm number 1
        entities = []
        land_count = self.map.count_land(0, 0, 512, 512)
        territory_count = int((land_count / (512.0 * 512.0)) * (
            MAX_TERRITORY_COUNT - MIN_TERRITORY_COUNT) + MIN_TERRITORY_COUNT)
        j = 512.0 / territory_count
        for i in range(territory_count):
            x1 = i * j
            y1 = 512 / 4
            x2 = (i + 1) * j
            y2 = y1 * 3
            flag = Territory(i, self, *self.get_random_location(
                zone=(x1, y1, x2, y2)))
            if i < territory_count / 2:
                team = self.team_1
            elif i > (territory_count - 1) / 2:
                team = self.team_2
            else:
                # odd number - neutral
                team = None
            flag.team = team
            entities.append(flag)
        return entities

    async def update(self):
        while True:
            start_time = time.monotonic()
            # Notify if update starts more than 4ms later than requested
            lag = start_time - self.world_time - UPDATE_FREQUENCY
            if lag > 0.004:
                log.debug(
                    "LAG before world update: {lag:.0f} ms", lag=lag * 1000)

            BaseProtocol.update(self)
            # Map transfer
            for player in list(self.connections.values()):
                if (player.map_data is not None and
                        not player.peer.reliableDataInTransit):
                    try:
                        player.continue_map_transfer()
                    except Exception:
                        traceback.print_exc()
            # Update world
            while (time.monotonic() - self.world_time) > UPDATE_FREQUENCY:
                self.loop_count += 1
                try:
                    self.world.update(UPDATE_FREQUENCY)
                    self.on_world_update()
                except Exception:
                    traceback.print_exc()
                self.world_time += UPDATE_FREQUENCY
            # Update network
            if time.monotonic() - self.last_network_update >= 1 / NETWORK_FPS:
                self.last_network_update = self.world_time
                try:
                    self.update_holds()
                    self.update_scores()
                except Exception:
                    traceback.print_exc()
                self.update_network()

            # Notify if update uses more than 70% of time budget
            lag = time.monotonic() - start_time
            if lag > (UPDATE_FREQUENCY * 0.7):
                log.debug("world update LAG: {lag:.0f} ms", lag=lag * 1000)

            delay = self.world_time + UPDATE_FREQUENCY - time.monotonic()
            await asyncio.sleep(delay)

    def update_network(self):
        if not len(self.players):
            return
        items = []
        highest_player_id = max(self.players)
        for i in range(highest_player_id + 1):
            position = orientation = None
            try:
                player = self.players[i]
                if (not player.filter_visibility_data and
                        not player.team.spectator):
                    world_object = player.world_object
                    position = world_object.position.get()
                    orientation = world_object.orientation.get()
            except (KeyError, TypeError, AttributeError):
                pass
            if position is None:
                position = (0.0, 0.0, 0.0)
                orientation = (0.0, 0.0, 0.0)
            items.append((position, orientation))
        world_update = loaders.WorldUpdate()
        # we only want to send as many items of the player list as needed, so
        # we slice it off at the highest player id
        world_update.items = items[:highest_player_id+1]
        if highest_player_id < MAX_LEGACY_PLAYERS:
            self.broadcast_contained(world_update, unsequenced=True)
            return
        # past 32 entries it is for the clients with Player Limit; the
        # others, when they are not held, read the 32 players they hold
        has_limit = lambda player: (
            player.has_extension(EXTENSION_PLAYERLIMIT))
        self.broadcast_contained(world_update, unsequenced=True,
                                 rule=has_limit)
        world_update.items = items[:MAX_LEGACY_PLAYERS]
        self.broadcast_contained(world_update, unsequenced=True,
                                 rule=lambda player: not has_limit(player))

    def set_map(self, map_obj):
        self.map = map_obj
        self.world.map = map_obj
        self.on_map_change(map_obj)
        for team in self.get_playing_teams():
            team.initialize()
        # the teams are fixed from here to the next map, and every client
        # starts it with no score and no target
        self._latch_teams()
        self._sent_scores = ({}, {}, 0)
        if self.game_mode == TC_MODE:
            self.reset_tc()
        self.players = {}
        if self.connections:
            data = ProgressiveMapGenerator(self.map, parent=True)
            for connection in list(self.connections.values()):
                if connection.player_id is None:
                    continue
                if connection.map_data is not None:
                    connection.disconnect()
                    continue
                connection.reset()
                connection._send_connection_data()
                connection.send_map(data.get_child())
        self.update_entities()

    def reset_game(self, player=None, territory=None):
        """reset the score of the game

        player is the player which should be awarded the necessary captures to
        end the game
        """
        for team in self.get_playing_teams():
            team.initialize()
        if self.game_mode == CTF_MODE:
            if player is None:
                player = list(self.players.values())[0]
            intel_capture = loaders.IntelCapture()
            intel_capture.player_id = player.player_id
            intel_capture.winning = True
            self.broadcast_contained(intel_capture, save=True)
        elif self.game_mode == TC_MODE:
            if territory is None:
                territory = self.entities[0]
            territory_capture = loaders.TerritoryCapture()
            territory_capture.object_index = territory.id
            territory_capture.winning = True
            territory_capture.state = territory.team.id
            self.broadcast_contained(territory_capture)
            self.reset_tc()
        for entity in self.entities:
            entity.update()
        for player in self.players.values():
            if player.team is not None:
                player.spawn()

    def get_name(self, name: str):
        '''
        Sanitizes `name` and modifies it so that it doesn't
        collide with other names connected to the server.

        Returns the fixed name.
        '''
        name = name.translate(NICKNAME_SPECIAL_CHARS)
        if not name:
            name = 'Deuce'
        new_name = name
        names = [p.name.lower() for p in self.players.values()]
        i = 0
        while new_name.lower() in names:
            i += 1
            new_name = name + str(i)
        return new_name

    def get_mode_mode(self):
        if self.game_mode == CTF_MODE:
            return 'ctf'
        elif self.game_mode == TC_MODE:
            return 'tc'
        return 'unknown'

    def get_random_location(self, force_land=True, zone=(0, 0, 512, 512)):
        x1, y1, x2, y2 = zone
        if force_land:
            x, y = self.map.get_random_point(x1, y1, x2, y2)
        else:
            x = random.randrange(x1, x2)
            y = random.randrange(y1, y2)
        z = self.map.get_z(x, y)
        return x, y, z

    def set_master(self):
        self.master_pool.reset()

        if self.master:
            for host in self.master_hosts:
                self.master_pool.add_descriptor(
                    host=host['host'],
                    port=host['port'],
                )

            self.master_pool.up()

    def get_player_count(self):
        count = 0
        for connection in self.connections.values():
            if connection.player_id is not None:
                count += 1
        return count

    def update_master(self):
        self.master_pool.update_player_count(self.get_player_count())

    def update_entities(self):
        map_obj = self.map
        for entity in self.entities:
            if check_nan(entity.x, entity.y, entity.z):
                continue

            moved = False
            if map_obj.get_solid(entity.x, entity.y, entity.z - 1):
                moved = True
                entity.z -= 1
                # while solid in block above (ie. in the space in which the
                # entity is sitting), move entity up)
                while map_obj.get_solid(entity.x, entity.y, entity.z - 1):
                    entity.z -= 1
            else:
                # get_solid can return None, so a more specific check is used
                while map_obj.get_solid(entity.x, entity.y, entity.z) is False:
                    moved = True
                    entity.z += 1
            if moved or self.on_update_entity(entity):
                entity.update()

    def broadcast_chat(self, message, global_message=None, sender=None,
                       team=None):
        for player in self.players.values():
            if player is sender:
                continue
            if player.deaf:
                continue
            if team is not None and player.team is not team:
                continue
            player.send_chat(message, global_message)

    # backwards compatability
    def send_chat(self, *args, **kwargs):
        """Deprecated: see broadcast_chat"""
        warnings.warn("use of deprecated send_chat,"
                      " use broadcast_chat instead",
                      DeprecationWarning, stacklevel=2)
        self.broadcast_chat(*args, **kwargs)

    def broadcast_chat_warning(self, message, team=None):
        """
        Send a warning message. This gets displayed
        as a yellow popup with sound for OpenSpades
        clients
        """
        self.broadcast_chat(self, "%% " + str(message), team=team)

    def broadcast_chat_notice(self, message, team=None):
        """
        Send a warning message. This gets displayed
        as a popup for OpenSpades
        clients
        """
        self.broadcast_chat(self, "N% " + str(message), team=team)

    def broadcast_chat_error(self, message, team=None):
        """
        Send a warning message. This gets displayed
        as a red popup with sound for OpenSpades
        clients
        """
        self.broadcast_chat(self, "!% " + str(message), team=team)

    def broadcast_chat_status(self, message, team=None):
        """
        Send a warning message. This gets displayed as a message in the status
        area at the top of the screen, where events such as intel pickups are
        also displayed.
        """
        self.broadcast_chat(self, "C% " + str(message), team=team)

    def set_fog_color(self, color):
        self.fog_color = color
        fog_color = loaders.FogColor()
        fog_color.color = make_color(*color)
        self.broadcast_contained(fog_color, save=True)

    def get_fog_color(self):
        return self.fog_color

    # events

    def on_cp_capture(self, cp):
        pass

    def on_game_end(self):
        pass

    def on_world_update(self):
        pass

    def on_map_change(self, map_):
        pass

    def on_base_spawn(self, x, y, z, base, entity_id):
        pass

    def on_flag_spawn(self, x, y, z, flag, entity_id):
        pass

    def on_update_entity(self, entity):
        pass
