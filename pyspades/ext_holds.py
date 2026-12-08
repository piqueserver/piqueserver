# Copyright (c) 2026 the Piqueserver Authors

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

"""Protocol extensions a client must have to be shown the game.

Most extensions are optional: a client without one plays all the same. A few
change what the game is, at times: a client without Player Limit cannot hold
a 33rd player, one without Teams and Scores knows two teams. While such an
extension is *required*, a client that did not negotiate it is **held**, and
every held client takes the same path, whatever it lacks:

* it is kept on the spectators, and its requests for a team are refused;
* it is sent the map, State Data, what is about itself and the server's
  chat, and nothing else: no World Update, nothing about another player;
* it is told in chat what its client lacks, once for all of it, again
  every ``HOLD_NOTICE_INTERVAL`` seconds;
* what it was not sent is kept, and sent in order when nothing holds it any
  more: it negotiated late, or the requirement ended.

The rest of it is in ``ServerConnection`` (``is_held``, ``hold_filter``).

For script authors: an extension is made a requirement in one call, on the
protocol, next to where the server offers it::

    def __init__(self, *arg, **kw):
        protocol.__init__(self, *arg, **kw)
        self.available_proto_extensions.append((MY_EXTENSION, 1))
        self.extension_holds.require_while(
            MY_EXTENSION, lambda: self.my_mode_is_on, name='My Extension')

``required`` is asked often, on every packet sent: keep it to reading an
attribute. The requirements of pyspades itself are registered in
``ServerProtocol.register_extension_holds``.

``unsafe``, optional, names the packets a client without the extension must
never be sent, held or not: ``unsafe(connection, data)`` is given the bytes
of a packet about to go to such a client and returns True to drop it.

This is not the ``mandate`` of a server that turns away a client without an
extension: a held client stays, watches, and is told why.
"""

from typing import Callable, List, Optional

from twisted.logger import Logger

log = Logger()


class ExtensionHold:
    """an extension that is required while ``required()`` is true"""

    __slots__ = ('ext_id', 'required', 'name', 'version', 'unsafe')

    def __init__(self, ext_id: int, required: Callable[[], bool],
                 name: Optional[str] = None, version: int = 1,
                 unsafe: Optional[Callable] = None) -> None:
        self.ext_id = ext_id
        self.required = required
        self.name = name or 'extension {}'.format(ext_id)
        self.version = version
        self.unsafe = unsafe

    def __repr__(self) -> str:
        return '<ExtensionHold {} ({})>'.format(self.ext_id, self.name)


class ExtensionHolds:
    """the extensions a protocol may require of its clients"""

    def __init__(self, protocol) -> None:
        self.protocol = protocol
        self._holds = {}  # ext_id -> ExtensionHold
        # bumped on every change: connections cache what they lack
        self.generation = 0

    def require_while(self, ext_id: int, required: Callable[[], bool],
                      name: Optional[str] = None, version: int = 1,
                      unsafe: Optional[Callable] = None) -> ExtensionHold:
        """require the extension of every client for as long as
        ``required()`` returns true. A second call for the same extension
        replaces the first."""
        hold = ExtensionHold(ext_id, required, name, version, unsafe)
        self._holds[ext_id] = hold
        self.generation += 1
        return hold

    def remove(self, ext_id: int) -> None:
        if self._holds.pop(ext_id, None) is not None:
            self.generation += 1

    def all(self) -> List[ExtensionHold]:
        return list(self._holds.values())

    def active(self) -> List[ExtensionHold]:
        """the extensions required right now. One the server does not offer
        is never required: no client could have it, and all would be held."""
        if not self._holds:
            return ()
        offered = None
        active = []
        for hold in self._holds.values():
            try:
                if not hold.required():
                    continue
            except Exception:
                log.failure("the requirement of {hold} failed", hold=hold)
                continue
            if offered is None:
                offered = self._offered()
            if hold.ext_id in offered:
                active.append(hold)
        return active

    def _offered(self):
        try:
            return dict(getattr(self.protocol, 'available_proto_extensions',
                                None) or ())
        except (TypeError, ValueError):
            return {}
