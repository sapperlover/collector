import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

import numpy as np

from power_benchmark import scaling


class ScalingTests(unittest.TestCase):
    def test_differences_and_holdout(self):
        rows = []

        def add(f, stage, p, q=10, size=None, issues=''):
            rows.append(dict(run='A', fps=f, q=q, stage=stage, power_mW=p, kB=size,
                             rx_Mbps=52, sleep_pct=70, issues=issues))

        add(0, 'offline', 4)
        add(0, 'connected', 11)
        for f in (1, 2, 4, 8):
            add(f, 'offline', 4+20*f)
            add(f, 'connected', 11+20*f)
            add(f, 'full', 11+30*f+(20 if f == 8 else 0), size=7)
        add(4, 'full', 999, size=6, issues='late_frames')
        for q, size in [(6, 10), (25, 4)]:
            add(4, 'connected', 90+q, q)
            add(4, 'full', 90+q+4*(3+size), q, size)
        pairs = scaling.paired(rows)
        p = next(r for r in pairs if r['fps'] == 4 and r['q'] == 10)
        self.assertEqual([p[k+'_mW'] for k in ['base', 'capture', 'connection', 'upload']], [4,80,7,40])
        self.assertEqual(p['valid_full'], 1)
        self.assertAlmostEqual(scaling.size_effect(pairs)[0]['upload_mJ_per_kB'], 1)
        tests = [t for t in scaling.linearity(pairs) if t['field'] == 'total_mW' and not t['anchor']]
        self.assertEqual([(t['fps'], t['error_mW']) for t in tests], [(2,0), (8,20)])
        self.assertEqual(scaling.link_effect([p, dict(p, run='B', total_mW=151, rx_Mbps=6)])[0]['delta_mJ_frame'], 5)
        self.assertEqual(scaling.link_effect([p, dict(p, run='B', rx_Mbps=None)]), [])

    def test_report_from_archive(self):
        plan = json.loads(subprocess.check_output([sys.executable, '-m', 'power_benchmark',
                          'sweep', 'scaling', '--seconds', '60', '--dry-run']))
        with tempfile.TemporaryDirectory() as t:
            folder = Path(t)
            ap = ['time,rx_bytes,rx_Mbps,rx_signal_dBm']
            epoch = 1797488414
            rate = 100
            x = np.zeros((len(plan), 60, rate), dtype=[('ua', '<f4'), ('d', '<u2')])
            logs = []
            for i, c in enumerate(plan):
                n = max(1, 60000//c['period'])
                sending = c['mode'] == 8 and not c['work']
                received = n if sending else 0
                start = epoch+60*i
                x['ua'][i] = 2000 if c['mode'] == 15 else 3000
                if n == 1:
                    x['ua'][i, :5] = 200000
                if sending:
                    x['ua'][i] = 20000
                    for j in range(2):
                        ts = datetime.fromtimestamp(start+j, timezone.utc).isoformat()
                        ap.append(f'{ts},{j*6000},58.5,-42')
                logs.append(dict(suite='scaling', case=i+1, config=c, time='test', start_epoch_s=start,
                                 device=dict(captured=n, build='mock', revision=8, sleep_us=1000),
                                 received=received, decoded=received, late_frames=0,
                                 jpeg_bytes_mean=6000 if sending else None, issues=[]))
            (folder/'all.jsonl').write_text('\n'.join(map(json.dumps, logs)))
            (folder/'ap.csv').write_text('\n'.join(ap))
            archive = folder/'test.ppk2'
            with zipfile.ZipFile(archive, 'w') as z:
                z.writestr('metadata.json', json.dumps(dict(formatVersion=2,
                           metadata=dict(startSystemTime=epoch*1000, samplesPerSecond=rate))))
                z.writestr('session.raw', x.tobytes())
            rows = scaling.load_run(folder, archive, 5)
            self.assertEqual(rows[0]['rx_Mbps'], 58.5)
            self.assertEqual(rows[1]['power_mW'], 10)
            self.assertGreater(rows[1]['full_mW'], 10)
            self.assertEqual(rows[2]['power_mW'], 15)
            self.assertFalse(any(r['issues'] for r in rows))
            p = next(p for p in scaling.paired(rows) if p['fps'] == 4 and p['q'] == 10)
            self.assertEqual(p['valid_full'], 3)
            self.assertEqual(p['upload_mW'], 85)
            scaling.save(folder/'cases.csv', rows)
            with (folder/'cases.csv').open(encoding='utf-8-sig') as f:
                self.assertEqual(len(list(csv.DictReader(f))), len(plan))
