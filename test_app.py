import os, sys, tempfile
os.environ.setdefault('DATA_DIR', tempfile.mkdtemp(prefix='ltx-test-'))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app
xml = app.search_xml('SNOS-494', {'found':True,'link':'magnet:?xt=urn:btih:ABC','chinese':False})
assert '<title>SNOS-494-LTX</title>' in xml, xml
assert '[LTX]' not in xml
xml2 = app.search_xml('SNOS-494', {'found':True,'link':'magnet:?xt=urn:btih:ABC','chinese':True})
assert '<title>SNOS-494-LTX-C</title>' in xml2, xml2
assert app.extract_code('snos494') == 'SNOS-494'
assert app.extract_code('FC2-PPV-21234567') == 'FC2-PPV-21234567'
empty = app.search_xml('XXXX-000', {'found':False})
assert '<item>' not in empty
# ed2k-only passes through (guid=ed2k link); candidate submit still
# rejects ed2k downstream (SakuraMedia issue #9), indexer supports it
ed = app.search_xml('DASS-151', {'found':True,'linkType':'ed2k','link':'ed2k://|file|x.mp4|1|ABC|/'})
assert '<item>' in ed and '<guid isPermaLink="false">ed2k://|file|x.mp4|1|ABC|/</guid>' in ed
assert '<caps>' in app.caps_xml()
# gate backoff must not open the circuit (JUL-959 regression)
c = app.LtxClient.__new__(app.LtxClient)
import threading, time
c.lock = threading.Lock(); c.circuit_until = 0; c.fail_streak = 0; c.last_call = 0
c._query_remote = lambda code: (_ for _ in ()).throw(app.GateError('gate backoff'))
for _ in range(3):
    assert c.query('JUL-959').get('error')
assert c.circuit_until == 0 and c.fail_streak == 0
c._query_remote = lambda code: (_ for _ in ()).throw(app.GateError('boom'))
for _ in range(3):
    c.query('JUL-959')
assert 0 < c.circuit_until - time.time() <= 300
# fault sensing: circuit open -> down flag (handler 503) + one alert; recovery notice
alerts = []
app.pushover = lambda t, m: alerts.append((t, m)) or True
app._health.update(down=False, last_alert=0.0)
c2 = app.LtxClient.__new__(app.LtxClient)
c2.lock = threading.Lock(); c2.circuit_until = 0; c2.fail_streak = 0; c2.last_call = 0
c2._query_remote = lambda code: (_ for _ in ()).throw(app.GateError('boom'))
r = [c2.query('ZZZZ-999') for _ in range(3)]
assert not r[0].get('down') and r[2].get('down') and app._health['down']
assert len(alerts) == 1 and '故障' in alerts[0][0]
assert c2.query('ZZZZ-999').get('down')  # circuit open: still down, no new alert
assert len(alerts) == 1
c2.circuit_until = 0
c2._query_remote = lambda code: {'found': False}
miss = c2.query('ZZZZ-998'); assert not miss.get('found') and not miss.get('down')  # true miss stays plain
assert not app._health['down'] and len(alerts) == 2 and '恢复' in alerts[1][0]
print('UNIT_OK')
