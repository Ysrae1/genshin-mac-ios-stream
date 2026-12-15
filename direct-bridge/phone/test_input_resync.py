"""Real relay/native state, fake clock/process only; no sockets or game input."""
import sys
from pathlib import Path
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'native-host'))
import server
from native_stream import NativeStreamService
from test_native_stream import FakeProcess
import test_server

class InputResyncTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0; self.packets = []; self.owner = 'a' * 32
        self.relay = server.Relay('fixture', self.packets.append, 3600, lambda: self.now)
        r = self.relay
        def release(o, g):
            with r.lock:
                if r.controller == o and r.owner_generation is g:
                    r.reset(stop=True, reason='native_disconnected', internal=True)
        self.native = NativeStreamService(window_id=1, capture_command=[sys.executable],
            lock=r.lock, clock=lambda: self.now, process_factory=FakeProcess,
            owner_is_current=lambda o,l: r.controller == o and r.lease == l,
            owner_is_alive=lambda o,g: r.controller == o and r.owner_generation is g,
            release_owner=release)
        r.media_owner_alive = self.native.has_active_owner
        self.lease = r.start(self.owner)['lease']; self.generation = r.owner_generation
        self.addCleanup(self.native.close)
    def open(self):
        return self.native.open(controller=self.owner, lease=self.relay.lease,
                                owner_generation=self.relay.owner_generation)
    def frame(self, lease=None, contacts=None):
        return self.relay.frame(self.owner, lease or self.lease, {'contacts': contacts or []})
    def down(self): return dict(id=1,phase=1,x=.5,y=.5)
    def rejected(self, fn, code='session_not_owned'):
        with self.assertRaises(server.Rejected) as caught: fn()
        self.assertEqual(caught.exception.code, code)
    def test_watchdog_preserves_live_media_and_rotates_once(self):
        peer = self.open(); self.frame(contacts=[self.down()]); self.now += .81
        self.relay.tick(); self.native.tick()
        self.assertEqual(self.relay.active, {}); self.assertTrue(self.relay.input_suspended)
        self.assertIs(self.relay.owner_generation, self.generation); self.assertFalse(peer.stopped.is_set())
        lease, count = self.relay.lease, len(self.packets)
        self.now += 2; self.relay.tick(); self.native.tick()
        self.assertEqual((self.relay.lease, len(self.packets)), (lease, count))
        self.rejected(lambda: self.frame(contacts=[self.down()]))
    def test_resume_before_watchdog_blocks_late_down_and_requires_empty(self):
        peer = self.open(); self.now += .2
        reply = self.relay.resume(self.owner); new = reply['lease']
        self.assertTrue(reply['resumed']); self.assertNotEqual(new,self.lease)
        self.rejected(lambda: self.frame(contacts=[self.down()]))
        self.rejected(lambda: self.frame(new,[self.down()]), 'input_resync_required')
        self.frame(new); self.frame(new,[self.down()])
        self.assertEqual(len(self.relay.active),1); self.assertFalse(peer.stopped.is_set())
    def test_resume_repeated_faults_not_lifetime_limited(self):
        peer=self.open()
        for _ in range(4):
            old=self.relay.lease; new=self.relay.resume(self.owner)['lease']
            self.assertNotEqual(old,new); self.frame(new)
        self.assertFalse(peer.stopped.is_set()); self.assertIs(self.relay.owner_generation,self.generation)
    def test_other_controller_and_absent_owner_cannot_resume(self):
        self.open(); state=(self.relay.lease,self.relay.owner_generation)
        self.rejected(lambda:self.relay.resume('b'*32)); self.assertEqual((self.relay.lease,self.relay.owner_generation),state)
        self.relay.reset(stop=True,internal=True)
        self.rejected(lambda:self.relay.resume(self.owner)); self.assertIsNone(self.relay.controller)
    def test_no_media_keeps_original_800ms_cleanup(self):
        self.rejected(lambda:self.relay.resume(self.owner))
        self.now += .81; self.relay.tick()
        self.assertIsNone(self.relay.controller); self.assertIsNone(self.relay.owner_generation)
    def test_initial_stream_with_no_received_packets_counts_as_live(self):
        peer=self.open(); self.now += .81; self.relay.tick(); self.native.tick()
        self.assertFalse(peer.stopped.is_set()); self.assertTrue(self.relay.input_suspended)
        self.assertTrue(self.relay.resume(self.owner)['resumed'])
    def test_stale_exit_lease_then_media_eof_releases_owner(self):
        peer=self.open(); self.now += .81; self.relay.tick()
        self.rejected(lambda:self.relay.reset(self.owner,self.lease,stop=True))
        self.native.finish(peer)
        self.assertIsNone(self.relay.controller); self.assertFalse(self.relay.input_suspended)
    def test_suspended_owner_without_media_is_cleaned_on_next_tick(self):
        self.open(); self.now += .81; self.relay.tick()
        self.native.stop(controller=self.owner); self.relay.tick()
        self.assertIsNone(self.relay.controller)
    def test_old_peer_finish_cannot_release_replacement_or_new_owner(self):
        old=self.open(); newer=self.open(); self.native.finish(old)
        self.assertFalse(newer.stopped.is_set()); self.assertEqual(self.relay.controller,self.owner)
        self.relay.reset(stop=True,internal=True); self.native.tick()
        self.relay.start('b'*32); self.native.finish(newer)
        self.assertEqual(self.relay.controller,'b'*32)
    def test_strict_resume_body_via_real_handler(self):
        handler=test_server.HTTPBoundaryTests().handler(); handler.path='/session'
        handler.server.relay=self.relay; handler.server.native_video=self.native
        self.relay.token='test-token'; handler.headers['X-Controller-Id']=self.owner
        replies=[]; handler._send=lambda status,body,**kw:replies.append((status,body))
        self.open()
        for body in ({'resume':1},{'resume':False},{'resume':True,'extra':0}):
            handler._body=lambda limit,b=body:b; handler.do_POST(); self.assertEqual(replies[-1][0],400)
        handler._body=lambda limit:{'resume':True}; handler.do_POST()
        self.assertEqual(replies[-1][0],200); self.assertTrue(replies[-1][1]['resumed'])

if __name__ == '__main__': unittest.main()
