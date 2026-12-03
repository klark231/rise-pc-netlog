"""The member channel (02 01) of the PC's quest session, answered by the bridge as the Switch host.

On PC a quest is a session of its own beside the room's, and the game opens it with an identity of its own (2026-12-03
21:31 log: room 8cd6884d, quest 26d2a82e) and its own numbering: it sends record 1 ("01") and waits for the host to
acknowledge it and send its own record 1, as the room session did at 21:30:27. The Switch keeps one session and only
knows the room identity: it never answers the quest one (the PC sent that record 115 times in a minute, never
acknowledged), so the quest session never saw its host.

QuestMember plays the host there: it acknowledges what the quest session sends and sends the host's record 1. Its other
records stay here (the Switch has no session to put them in) and go to the log, a few of each, to see what the quest
session asks for.
"""
import threading

from . import wire

HELLO = b"\x01"


class QuestMember:
    def __init__(self, send, log=print):
        self.send, self.log = send, log
        self.host_id = self.pc_id = None
        self.last_rx = 0
        self.unacked = []
        self.next_seq = 1
        self.logged = {}
        self.lock = threading.Lock()

    def _flush(self) -> None:
        if self.host_id is None or self.pc_id is None:
            return
        self.send(wire.encode(wire.build(wire.MEMBER, self.host_id, self.pc_id, self.last_rx, self.unacked[-16:])))

    def from_pc(self, payload: bytes) -> None:
        p = wire.parse(payload)
        if p is None:
            return
        _, sender, receiver, ack, recs = p
        with self.lock:
            if self.pc_id is None:
                self.pc_id, self.host_id = sender, receiver
                self.unacked.append((self.next_seq, HELLO))
                self.next_seq += 1
                self.log("[quest member] the quest session (identity %s) greets the host %s: answered as the host"
                         % (sender.hex(), receiver.hex()))
            self.unacked = [(s, r) for s, r in self.unacked if 0 < ((s - ack) & 0xFFFF) < 0x8000]
            for seq, r in recs:
                d = (seq - self.last_rx) & 0xFFFF
                if d != 1:
                    continue  # had it already (or a gap: wait for the resend)
                self.last_rx = seq
                if r != HELLO:
                    k = r[:1].hex()
                    n = self.logged.get(k, 0) + 1
                    self.logged[k] = n
                    if n <= 5:
                        self.log("[quest member] the quest session's record %d (%d bytes, kept here): %s"
                                 % (seq, len(r), r[:48].hex()))
            self._flush()

    def tick(self) -> None:
        """Every half second: the host's records again until the quest session acknowledges them"""
        with self.lock:
            if self.unacked:
                self._flush()
