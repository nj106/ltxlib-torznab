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
print('UNIT_OK')
