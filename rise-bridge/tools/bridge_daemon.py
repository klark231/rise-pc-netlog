#!/usr/bin/env python3
import argparse, base64, os, socket, struct, sys, threading, time, zlib
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from bridge import gamemsg, hellomap, hublink, joinmsgs, lobby, questmember, wire
from bridge.station import Station

CON_REQ, CON_ANS = b"SteamConReq\x00", b"SteamConAns\x00"
# The Steam ID the DLL gives the Switch host (src/bridge.cpp kHostId); the lobby answers name the host by it
HOST_SID = 0x0110000100000000 | 0x4B1D0000

class Daemon:
    def __init__(self, server, room, name, port, log=print):
        self.server, self.room, self.name, self.log = server, room, name, log
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", port))
        self.dll = None
        self.hubs = []
        self.link = self.station = None
        self.pc_lobby = self.sw_lobby = None
        self._reset_routes()
        here = os.path.dirname(os.path.abspath(__file__))
        self.hello_map = hellomap.find(os.getcwd(), os.path.join(here, ".."), here, os.path.dirname(os.path.abspath(sys.argv[0])))
        self.log("hello map: %s" % ("loaded" if self.hello_map else "none"))
        # A dump of the game's messages in full, to compare what a PC and a Switch send (hunter and quest member info are
        # not understood by the other side): rise_msgdump.txt next to rise_bridge_log.txt, overwritten at each start.
        app_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(sys.argv[0]))
        self._dump_seen, self._dump_n, self._dump_path = {}, 0, os.path.join(app_dir, "rise_msgdump.txt")
        try:
            open(self._dump_path, "w").close()
        except OSError:
            self._dump_path = None

    # ---- which Steam channel a Switch message goes to the game on ----------------------------------------------------
    #
    # On PC each session is a lobby with its own Steam channel, the room's and a quest's beside it, and each session has
    # its own identity: the 4 bytes every member (02 01) and game (04 02) message carries as sender and receiver. The
    # Switch keeps one session, and everything it sends is addressed to the identity the PC's room session gave it.
    # Build 9 sent its member and game messages to the quest's channel while a quest was on: the quest session dropped
    # them (not its identity) and the room's never got them. 2026-12-03 21:31: the port host's member record 2 (its room)
    # went unacknowledged for a minute, its numbered messages stalled behind it, and in the quest it had the PC as not
    # ready; in the PC's own quest the game never used another channel, so they waited 3 s each time.
    # Build 10: each message goes to the channel the game sends from the identity it is addressed to (the room's, in
    # every log so far); control (01 02) back on the channel the game last sent control on, as before. The quest
    # session's own member channel is answered here (questmember.QuestMember).

    def _reset_routes(self) -> None:
        self.quest_on = False
        self.room_chan = None      # the room's channel (the last the game used outside a quest)
        self.kind_chan = {}        # wire channel (01 02, 02 01, 04 02) -> the Steam channel the game last sent it on
        self.id_chan = {}          # the game's identities (sender of its 02 01 / 04 02 messages) -> its Steam channel
        self.room_id = None        # the identity of the room session (the one the Switch addresses)
        self.quest_member = {}     # channel -> QuestMember, for a quest session's own identity
        self.quest_chans = set()   # channels a quest session used (never taken for the room's afterwards)
        self.quest_id = None       # the quest session's own identity (the PC joined a Switch quest), and its channel
        self.quest_id_chan = None
        self.copied = {}           # for the log: kind of quest-identity rewriting -> count
        self.routed = {}           # for the log: (kind, where) -> count

    def _note_route(self, kind, where) -> None:
        k = (kind.hex() if kind else "?", where)
        n = self.routed.get(k, 0) + 1
        self.routed[k] = n
        if n in (1, 10, 100) or n % 1000 == 0:
            self.log("[route] Switch %s -> %s (x%d)" % (k[0], where, n))

    def _pc_sent_on(self, chan, payload) -> None:
        """The game sent a message on this channel: learn the room's channel and which identity sends where"""
        if chan is None or not payload:
            return
        kind = payload[:2]
        self.kind_chan[kind] = chan
        if self.quest_on and self.room_chan is not None and chan != self.room_chan:
            self.quest_chans.add(chan)
        if (not self.quest_on and kind in (wire.MEMBER, wire.GAME, wire.CONTROL) and self.room_chan != chan
                and chan not in self.quest_chans):
            self.room_chan = chan
            self.log("[route] the room's channel: %d (%08x)" % (chan, chan & 0xFFFFFFFF))
        if kind in (wire.MEMBER, wire.GAME) and len(payload) >= 10:
            ident = payload[2:6]
            if self.id_chan.get(ident) != chan:
                self.id_chan[ident] = chan
                self.log("[route] the game's identity %s sends on channel %d (%08x)" % (ident.hex(), chan, chan & 0xFFFFFFFF))
            if chan == self.room_chan and self.room_id != ident:
                self.room_id = ident

    def _quest_member_for(self, chan, payload) -> bool:
        """A member message of a session other than the room's (the quest's own identity): answered here, True"""
        if chan is None or self.room_chan is None or chan == self.room_chan or payload[:2] != wire.MEMBER:
            return False
        if len(payload) < 10 or payload[2:6] == self.room_id:
            return False
        if self.quest_id != payload[2:6]:
            self.quest_id, self.quest_id_chan = payload[2:6], chan
            self.log("[quest copy] the quest session's identity %s on channel %08x: its game messages go to the Switch as "
                     "the room's %s, and the Switch's game messages go to it too" % (payload[2:6].hex(), chan & 0xFFFFFFFF,
                                                                                    self.room_id.hex() if self.room_id else "?"))
        q = self.quest_member.get(chan)
        if q is None:
            q = questmember.QuestMember(lambda m, c=chan: self.reply("RECVC %d %s" % (c, joinmsgs.steam_wrap(m).hex())), self.log)
            self.quest_member[chan] = q
        q.from_pc(payload)
        return True

    def _note_copy(self, what) -> None:
        n = self.copied.get(what, 0) + 1
        self.copied[what] = n
        if n in (1, 10, 100) or n % 1000 == 0:
            self.log("[quest copy] %s (x%d)" % (what, n))

    def _to_game_routed(self, payload: bytes) -> None:
        """A Switch game message to the game, on the channel of the session it is addressed to"""
        hexs = joinmsgs.steam_wrap(payload).hex()
        p = wire.decode(payload)
        kind = p[:2] if p else None
        if kind == wire.CONTROL:
            c = self.kind_chan.get(wire.CONTROL, self.room_chan)
            where = "control, last used"
        elif kind in (wire.MEMBER, wire.GAME) and len(p) >= 10 and p[6:10] in self.id_chan:
            c = self.id_chan[p[6:10]]
            where = "room" if c == self.room_chan else "its addressee's channel %08x" % (c & 0xFFFFFFFF)
        else:
            c = self.room_chan
            where = "room"
        self._note_route(kind, where)
        self.reply(("RECVC %d %s" % (c, hexs)) if c is not None else ("RECV " + hexs))
        # The PC in a Switch quest: its quest session (an identity of its own, on the quest's channel) loads the quest
        # from the host's game messages, which the Switch addresses to the room identity (it has one session). A copy
        # goes to the quest session, addressed to it (2026-12-03 22:21: without it the quest session never heard the
        # host, the PC sat in Now Loading and the port waited for it).
        if (kind == wire.GAME and self.quest_on and self.quest_id and self.quest_id_chan is not None and len(p) >= 10
                and p[6:10] == self.room_id):
            q = wire.encode(p[:6] + self.quest_id + p[10:])
            self.reply("RECVC %d %s" % (self.quest_id_chan, joinmsgs.steam_wrap(q).hex()))
            self._note_copy("the host's game message copied to the quest session")

    def _dump(self, direction: str, data: bytes) -> None:
        """direction: "pc>sw" (what the game sent) or "sw>pc" (what the Switch host sent), the message as it arrived, before
        any rewriting. Every size's first 6 messages, then every message of 90+ bytes (the hunter / member info ones)
        up to a cap, so the file stays a few MB."""
        if not self._dump_path or not data or self._dump_n >= 3000:
            return
        k = (direction, len(data))
        self._dump_seen[k] = self._dump_seen.get(k, 0) + 1
        if self._dump_seen[k] > 6 and len(data) < 90:
            return
        self._dump_n += 1
        try:
            with open(self._dump_path, "a", encoding="utf-8") as f:
                f.write("%s %s len %d #%d %s\n" % (time.strftime("%H:%M:%S"), direction, len(data), self._dump_seen[k], data.hex()))
        except OSError:
            self._dump_path = None

    def reply(self, text: str) -> None:
        if self.dll:
            self.sock.sendto(text.encode(), self.dll)

    def hub_lines(self):
        out = ["HUBS"]
        for i, (hid, info) in enumerate(self.hubs):
            ni = hublink.NetInfo(info)
            nodes = list(ni.nodes())
            host = next((n["name"] for n in nodes if n["node"] == 0), "?")
            adv = ni.advertise[0x10:]
            out.append("H %d %s %d %s" % (i, host.encode().hex(), len(nodes), base64.b64encode(adv).decode()))
        return "\n".join(out)

    def join(self, index: int) -> None:
        try:
            hid = self.hubs[index][0]
            import hashlib
            mac = bytes([0x02]) + hashlib.sha1(self.name.encode()).digest()[:5]
            state = "?"
            for attempt in range(1, 4):
                link = hublink.Link(mac, self.name, bridge=True)
                link.join(self.server, hid, self.room)
                st = Station(link, log=self.log)
                st.on_game = self.from_switch
                st.on_leave = lambda addr: self.reply("LEFT")
                st.start()
                self.link, self.station = link, st
                for _ in range(80):
                    if st.state == "in":
                        self._lobbies(st)
                        self.reply("JOINED")
                        return
                    time.sleep(0.1)
                state = st.state
                self.log("join try %d: state %s" % (attempt, state))
                link.leave()
                self.link = self.station = None
                time.sleep(1.0)
            self.reply("ERR the host didn't take us in (state %s)" % state)
        except Exception as e:
            self.log("join failed: %s" % e)
            self.reply("ERR %s" % e)

    def _lobbies(self, st) -> None:
        """The lobby channel isn't passed through: the bridge is the PC's host there, and the Switch host's joiner
        (bridge/lobby.py). A thread sends the PC host's keep-alives while this station lasts."""
        # The PC plays as the slot the Switch host gave this station: its address is 169.254.x.(slot + 1)
        index = (st.link.address & 0xFF) - 1
        if not 1 <= index <= 3:
            self.log("station address %08x: no player slot in it, the PC goes in as player 3" % st.link.address)
            index = 3
        # Each lobby of the game has its own Steam channel (the hub's is 0xB1D60001, the quest lobby's 0xB1D60020): a lobby
        # of its own here too, and its answers go back on its own channel ("RECVC <channel> <hex>"). One lobby for both
        # (before) meant the quest lobby got the room's keep-alives and the room got the quest's answers (2026-11-26 logs:
        # the PC repeated its quest join for 22 s, never taking the host's answer).
        self.lobby_index = index
        self.lobby_chan = None   # the channel of the room's lobby, the first one the game sends a lobby message on
        self.pc_quest = {}       # channel -> PcLobby for the other lobbies

        def to_game(m, chan=None):
            c = self.lobby_chan if chan is None else chan
            hexs = joinmsgs.steam_wrap(m).hex()
            self.reply(("RECVC %d " % c + hexs) if c is not None else ("RECV " + hexs))
        self.pc_lobby = lobby.PcLobby(HOST_SID, to_game, self.log, index)
        self._to_game = to_game
        self.sw_lobby = lobby.SwitchLobby(lambda m: st.send_game(st._host()[0], m), self.log)

        def ticks(pc=self.pc_lobby):
            while self.station is st and self.pc_lobby is pc:
                time.sleep(0.5)
                try:
                    pc.tick()
                    for q in list(self.pc_quest.values()):
                        q.tick()
                    for q in list(self.quest_member.values()):
                        q.tick()
                except Exception as e:
                    self.log("lobby keep-alive: %s" % e)
        threading.Thread(target=ticks, daemon=True).start()

    def from_switch(self, addr: int, payload: bytes) -> None:
        p = wire.decode(payload)
        if p is not None and p[:2] == wire.LOBBY:
            if self.sw_lobby:
                self.sw_lobby.from_host(p)
            return
        self.log("Switch host -> game: %d bytes" % len(payload))
        self._dump("sw>pc", payload)
        fixed = gamemsg.to_pc(payload)
        if fixed != payload:
            self.log("the host's platform message made the way a PC sends it, same identity %s"
                     % gamemsg.identity(fixed).hex())
            payload = fixed
        self._to_game_routed(payload)

    def _pc_lobby_for(self, chan):
        """The lobby that talks to the game on this Steam channel: the room's for the first channel a lobby message comes
        on, one made for each other channel (a quest's) with the same slot, answering as a quest lobby."""
        if chan is None:
            return self.pc_lobby
        if self.lobby_chan is None:
            self.lobby_chan = chan
        if chan == self.lobby_chan:
            return self.pc_lobby
        q = self.pc_quest.get(chan)
        if q is None:
            self.log("[lobby] a lobby on channel %d (%08x) besides the room's: answering it on its own" % (chan, chan & 0xFFFFFFFF))
            q = lobby.PcLobby(HOST_SID, lambda m, c=chan: self._to_game(m, c), self.log, self.lobby_index, quest=True)
            self.pc_quest[chan] = q
        return q

    def to_switch(self, data: bytes, chan=None) -> None:
        if data.startswith(b"SteamCon"):
            if data == CON_REQ:
                self.reply("RECV " + CON_ANS.hex())
            return
            
        game = joinmsgs.steam_unwrap(data)
        p = wire.decode(game) if game else None
        self._pc_sent_on(chan, p)  # (a quest lobby's first message is often what tells the quest's channel)
        if p is not None and p[:2] == wire.LOBBY:
            if self.pc_lobby:
                self._pc_lobby_for(chan).from_pc(p)
            return
        if p is not None and self._quest_member_for(chan, p):
            return
        # The quest session's own game messages: the Switch knows the PC by its room identity only
        if (p is not None and p[:2] == wire.GAME and len(p) >= 10 and self.quest_id and p[2:6] == self.quest_id
                and self.room_id):
            p = p[:2] + self.room_id + p[6:]
            game = wire.encode(p)
            self._note_copy("the quest session's game message sent as from the room identity")
        self.log("game -> Switch host: %d bytes" % (len(game) if game else 0))
        if game:
            self._dump("pc>sw", game)

        # Everything else goes to the host as it is, the platform message with the Switch's platform byte (and the
        # same identity: every member message the PC sends afterwards carries it).
        st = self.station
        if game is None or st is None or st.state != "in":
            return
            
        host, host_mac = st._host()
        if host:
            if self.hello_map and host_mac and hellomap.is_hello(game):
                game = self.hello_map.message_for(host_mac)
            fixed = gamemsg.to_switch(game)
            if fixed != game:
                self.log("the game's platform message made the way a Switch sends it, same identity %s"
                         % gamemsg.identity(fixed).hex())
                game = fixed
            st.send_game(host, game)

    def handle(self, line: str) -> None:
        cmd, _, arg = line.strip().partition(" ")
        if cmd == "LIST":
            try:
                self.hubs = hublink.list_hubs(*self.server, self.room)
                self.reply(self.hub_lines())
            except Exception as e:
                self.reply("ERR %s" % e)
        elif cmd == "JOIN":
            threading.Thread(target=self.join, args=(int(arg),), daemon=True).start()
        elif cmd == "QUEST":      # the DLL: a quest lobby made or joined ("1"), or left ("0"); for the log now
            on = arg.strip() == "1"
            if on != self.quest_on:
                self.log("[route] quest %s" % ("on (the Switch's messages still go where they are addressed)" if on else "over"))
            self.quest_on = on
            if not on:
                self.quest_member = {}
                self.quest_id = self.quest_id_chan = None
        elif cmd == "LOG":
            self.log("[dll] " + arg)           # the DLL's own log lines (rise_netlog.txt isn't always complete)
        elif cmd == "SEND":
            self.to_switch(bytes.fromhex(arg))
        elif cmd == "SENDC":       # the same with the Steam channel it was sent on: "SENDC <channel> <hex>"
            c, _, h = arg.partition(" ")
            self.to_switch(bytes.fromhex(h), int(c))
        elif cmd == "LEAVE" and self.link:
            self.log("the game left the lobby")
            if self.station:
                self.station.leave_session()
                time.sleep(0.2)
            self.link.leave()
            self.link = self.station = None
            self.pc_lobby = self.sw_lobby = None
            self.pc_quest, self.lobby_chan = {}, None
            self._reset_routes()

    def run(self) -> None:
        self.log("bridge daemon on 127.0.0.1:%d" % self.sock.getsockname()[1])
        while True:
            data, addr = self.sock.recvfrom(65535)
            self.dll = addr
            try:
                self.handle(data.decode())
            except Exception as e:
                self.log("bad datagram %r: %s" % (data[:40], e))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("server")
    ap.add_argument("--key", default="")
    ap.add_argument("--name", default="PCBridge")
    ap.add_argument("--listen", type=int, default=39600)
    a = ap.parse_args()
    host, _, port = a.server.partition(":")
    Daemon((host, int(port or 39510)), hublink.room_of_key(a.key), a.name, a.listen).run()

if __name__ == "__main__":
    main()
