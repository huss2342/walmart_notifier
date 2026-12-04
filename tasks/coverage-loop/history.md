# Coverage loop history

On-time = new $80+ items whose worst-case discovery delay is 60 s or less (delay_bounds.py).

| date | extension | window | on time (no outage) | items | change |
|---|---|---|---|---|---|
| 2026-11-25 | 2.32.8 | 95 h | 88.5% | 174 | baseline before 2.32.9 |
| 2026-11-27 | 2.32.9 | 47.9 h | 86.4% (80.5% incl. 11-26 outage) | 81 (+6 outage) | search reallocation at equal load: no gain |
| 2026-11-28 | 2.32.9 (2.32.10 shipped) | 58.9 h | 85.7% (80.4% incl. 11-26 outage) | 91 (+6 outage) | min79 pages 5-6 after the $80+ block at 40 s, not 3 min (equal load) |
| 2026-11-30 | 2.32.9 code (2.32.10 live from 11-30 10:24) | 47.5 h | 79.5% (77.5% incl. 11-30 restart gap; 88.6% excl. degraded Nov 29 21:00-02:38 tab stretch) | 39 (+1 outage) | none: 2.32.10 had not been running; measure it next run |
| 2026-12-02 | 2.32.10 (2.32.11 shipped) | 47.6 h | 85.7% (no outage; 87.1% excl. Nov 30 12:30-15:10 slow-Walmart stretch) | 63 | direct reads abandoned after 10 s (slow answers held the only request slot; equal load) |
| 2026-12-04 | 2.32.10 (2.32.11 not reloaded) | 48.0 h | 82.5% (no outage) | 97 | none: 2.32.11 still unmeasured; late = 9 member searches, 7 requests tab (5 tab-only), 1 departments |
