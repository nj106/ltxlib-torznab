import os, sys
os.environ.setdefault('DATA_DIR','/tmp/ltx-test-data')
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
print('UNIT_OK')
